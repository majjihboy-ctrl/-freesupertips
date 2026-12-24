"""Odds-free pick selection.

Bookmaker prices are never read here. A pick is chosen from the model's own
probabilities and our own graded history in two steps:

1. CALIBRATE. The model's stated probability is replaced by what actually
   happened to similar statements in our history: among finished matches, how
   often did "Over 1.5 at 80-89%" really land? Sparse bins are pulled toward
   the stated probability (shrinkage), so one lucky week cannot move a number.

2. CHOOSE BY INFORMATION, NOT BY SAFETY. The likeliest market in a match is
   usually a generic one (Over 1.5 lands about three games in four anywhere).
   Saying it tells the reader nothing. For each selection we measure how far
   the calibrated probability sits above that selection's everyday hit rate
   (the KL divergence in bits). The pick with the most information wins; a
   probability floor keeps coin-flips out.

Probabilities are on a 0-100 scale, as in market_picks.py.
"""
import math
import re
from collections import defaultdict

from django.core.cache import cache
from django.utils import timezone
from datetime import timedelta

from .market_picks import extract_family_selections

SHRINK_K = 20          # pseudo-observations pulling a sparse bin toward the stated probability
LEAGUE_SHRINK_K = 30   # pseudo-observations pulling a league's bin toward the all-league value
MIN_CLASS_N = 40       # below this a class has no trustworthy everyday rate
MIN_PROB = 60.0        # calibrated floor for a pick
CACHE_KEY = "pick_engine_stats_v3"
CACHE_SECONDS = 6 * 3600
LOOKBACK_DAYS = 240

GRADABLE_MARKETS = {"match_result", "double_chance", "btts", "over_under", "draw_no_bet"}


def pick_selections(markets, home, away):
    """Every selection a single-match pick can be: the multibet families plus
    the "No" side of both-teams-to-score (multibets only offer "Yes")."""
    out = list(extract_family_selections(markets, home, away))
    btts = (markets or {}).get("btts") or {}
    try:
        no = float(btts["prob_no"]) if btts.get("prob_no") is not None else 100.0 - float(btts["prob_yes"])
    except (KeyError, TypeError, ValueError):
        no = None
    if no is not None:
        out.append(("btts", "BTTS: No", no))
    return out


def selection_class(market_type, label, home, away):
    """Stable key for a kind of selection, independent of team names."""
    label = (label or "").strip()
    low = label.lower()
    if market_type == "match_result":
        return {"home win": "1x2:home", "away win": "1x2:away", "draw": "1x2:draw"}.get(low)
    if market_type == "btts":
        return "btts:yes" if low.endswith("yes") else "btts:no"
    if market_type == "over_under":
        m = re.match(r"^(over|under)\s+([\d.]+)\s+goals$", low)
        return f"ou:{m.group(1)}_{m.group(2)}" if m else None
    if market_type == "draw_no_bet":
        name = label.split(":", 1)[-1].strip()
        if name == home:
            return "dnb:home"
        if name == away:
            return "dnb:away"
        return None
    if market_type == "double_chance":
        body = label.split(":", 1)[-1].strip()
        if body == f"{home} or Draw":
            return "dc:home_draw"
        if body == f"{away} or Draw":
            return "dc:away_draw"
        if body == f"{home} or {away}":
            return "dc:home_away"
        return None
    return None


def grade_class(cls, hs, as_):
    """True / False, or None for a push (DNB on a draw) or an unknown class."""
    if cls is None or hs is None or as_ is None:
        return None
    total = hs + as_
    if cls == "1x2:home":
        return hs > as_
    if cls == "1x2:away":
        return as_ > hs
    if cls == "1x2:draw":
        return hs == as_
    if cls == "btts:yes":
        return hs > 0 and as_ > 0
    if cls == "btts:no":
        return not (hs > 0 and as_ > 0)
    if cls.startswith("ou:"):
        side, line = cls[3:].split("_")
        return total > float(line) if side == "over" else total < float(line)
    if cls == "dnb:home":
        return None if hs == as_ else hs > as_
    if cls == "dnb:away":
        return None if hs == as_ else as_ > hs
    if cls == "dc:home_draw":
        return hs >= as_
    if cls == "dc:away_draw":
        return as_ >= hs
    if cls == "dc:home_away":
        return hs != as_
    return None


def _bin(prob):
    return max(0, min(int(prob // 10), 9))


def build_stats(rows):
    """rows: iterable of (markets, home_name, away_name, home_score, away_score)
    or the same plus a league key, for FINISHED matches.
    Returns {class: {"n", "hits", "bins": {bin: [n, hits]},
                     "lg": {league: {bin: [n, hits]}}}}."""
    stats = defaultdict(lambda: {"n": 0, "hits": 0, "bins": defaultdict(lambda: [0, 0]),
                                 "lg": defaultdict(lambda: defaultdict(lambda: [0, 0]))})
    for row in rows:
        markets, home, away, hs, as_ = row[:5]
        league = row[5] if len(row) > 5 else None
        for market_type, label, prob in pick_selections(markets, home, away):
            if market_type not in GRADABLE_MARKETS or prob is None:
                continue
            cls = selection_class(market_type, label, home, away)
            hit = grade_class(cls, hs, as_)
            if cls is None or hit is None:
                continue
            s = stats[cls]
            s["n"] += 1
            s["hits"] += 1 if hit else 0
            for b in ([s["bins"][_bin(prob)]] +
                      ([s["lg"][str(league)][_bin(prob)]] if league is not None else [])):
                b[0] += 1
                b[1] += 1 if hit else 0
    return {c: {"n": s["n"], "hits": s["hits"], "bins": {k: list(v) for k, v in s["bins"].items()},
                "lg": {lg: {k: list(v) for k, v in bins.items()} for lg, bins in s["lg"].items()}}
            for c, s in stats.items()}


def calibrated(prob, cls, stats, league=None):
    """Stated probability corrected by what happened in its bin, then by what
    happened in the same bin in this league. Each level is shrunk toward the
    one above it, so a league with little history barely moves the number.
    Falls back to the stated value when we have no history for the class."""
    s = (stats or {}).get(cls)
    if not s:
        return float(prob)
    n, hits = s["bins"].get(_bin(prob), [0, 0])
    p = (hits + SHRINK_K * prob / 100.0) / (n + SHRINK_K)
    if league is not None:
        ln, lhits = (s.get("lg") or {}).get(str(league), {}).get(_bin(prob), [0, 0])
        p = (lhits + LEAGUE_SHRINK_K * p) / (ln + LEAGUE_SHRINK_K)
    return max(1.0, min(99.0, p * 100.0))


def calibrated_selections(markets, home, away, stats, league=None):
    """[(market_type, label, raw, probability, class)] for every gradable
    selection. Home, draw and away are calibrated one by one, so on their own
    they need not add up to 100; they are scaled here so that they do."""
    rows = []
    for market_type, label, raw in pick_selections(markets, home, away):
        cls = selection_class(market_type, label, home, away)
        if market_type not in GRADABLE_MARKETS or raw is None or cls is None:
            continue
        rows.append([market_type, label, raw, calibrated(raw, cls, stats, league), cls])
    result = [r for r in rows if r[0] == "match_result"]
    total = sum(r[3] for r in result)
    if len(result) == 3 and total > 0:
        for r in result:
            r[3] = max(1.0, min(99.0, r[3] * 100.0 / total))
    return [tuple(r) for r in rows]


def xg_conflict(cls, markets):
    """True when the model's own expected goals clearly disagree with a
    selection (e.g. "Over 2.5" while the two sides add up to 1.9 xG).
    Conservative thresholds: only an obvious contradiction counts."""
    xg = (markets or {}).get("expected_goals") or {}
    try:
        h, a = float(xg["home"]), float(xg["away"])
    except (KeyError, TypeError, ValueError):
        return False
    total, low = h + a, min(h, a)
    limits = {
        "ou:over_1.5": total < 1.7, "ou:over_2.5": total < 2.3, "ou:over_3.5": total < 2.9,
        "ou:under_1.5": total > 2.1, "ou:under_2.5": total > 2.9, "ou:under_3.5": total > 3.6,
        "btts:yes": low < 0.85, "btts:no": low > 1.4,
    }
    if cls in limits:
        return limits[cls]
    if cls in ("1x2:home", "dnb:home", "dc:home_draw"):
        return a - h > 0.3
    if cls in ("1x2:away", "dnb:away", "dc:away_draw"):
        return h - a > 0.3
    return False


def everyday_rate(cls, stats):
    """How often this kind of selection lands across ALL matches, in percent,
    or None when the class has too little history to trust."""
    s = (stats or {}).get(cls)
    if not s or s["n"] < MIN_CLASS_N:
        return None
    return s["hits"] / s["n"] * 100.0


def info_bits(p, base):
    """KL divergence (bits) of the calibrated probability from the everyday
    rate. Zero when the model is not above the everyday rate."""
    p, b = p / 100.0, base / 100.0
    p = min(max(p, 1e-6), 1 - 1e-6)
    b = min(max(b, 1e-6), 1 - 1e-6)
    if p <= b:
        return 0.0
    return p * math.log2(p / b) + (1 - p) * math.log2((1 - p) / (1 - b))


def choose_pick(markets, home, away, stats=None, min_prob=MIN_PROB, league=None, use_xg=True):
    """Returns a dict with market_type, label, raw, probability (calibrated),
    base_rate, bits; or None when the match has no gradable selection.
    `league` turns on the per-league calibration; `use_xg` skips selections
    the model's own expected goals contradict (see xg_conflict)."""
    best = None
    for market_type, label, raw, prob, cls in calibrated_selections(markets, home, away, stats, league):
        base = everyday_rate(cls, stats)
        bits = info_bits(prob, base) if base is not None else 0.0
        cand = {"market_type": market_type, "label": label, "raw": raw, "probability": prob,
                "base_rate": base, "bits": bits, "class": cls}
        # Eligible picks (above the floor) rank by information, then probability.
        # With no history at all every pick has 0 bits, so this is plain
        # highest-probability, the old behaviour, until history exists.
        eligible = prob >= min_prob and not (use_xg and xg_conflict(cls, markets))
        key = (1 if eligible else 0, bits if eligible else 0.0, prob)
        if best is None or key > best[0]:
            best = (key, cand)
    return best[1] if best else None


FOLD_LOCK = "calibration-fold-lock"


def fold_finished(limit=5000):
    """Add finished, not-yet-counted matches to the permanent CalibrationCell
    totals (all-league and per-league rows), then mark them counted. Returns
    how many predictions were folded."""
    from django.db import transaction
    from .models import CalibrationCell, Prediction
    if not cache.add(FOLD_LOCK, 1, 120):
        return 0
    try:
        settled = timezone.now() - timedelta(hours=3)
        preds = list(Prediction.all_objects
                     .filter(source="bzzoiro", calibrated=False, match__status="finished",
                             match__kickoff__lt=settled,
                             match__home_score__isnull=False, match__away_score__isnull=False)
                     .select_related("match__home_team", "match__away_team")[:limit])
        if not preds:
            return 0
        stats = build_stats((p.markets or {}, p.match.home_team.name, p.match.away_team.name,
                             p.match.home_score, p.match.away_score, p.match.league_id) for p in preds)
        adds = {}
        for cls, s in stats.items():
            for b, (n, h) in s["bins"].items():
                adds[(cls, "", int(b))] = (n, h)
            for lg, bins in s["lg"].items():
                for b, (n, h) in bins.items():
                    adds[(cls, str(lg), int(b))] = (n, h)
        with transaction.atomic():
            existing = {(c.cls, c.league_key, c.bin): c for c in CalibrationCell.objects.select_for_update()
                        .filter(cls__in={k[0] for k in adds})}
            new, upd = [], []
            for key, (n, h) in adds.items():
                cell = existing.get(key)
                if cell:
                    cell.n += n
                    cell.hits += h
                    upd.append(cell)
                else:
                    new.append(CalibrationCell(cls=key[0], league_key=key[1], bin=key[2], n=n, hits=h))
            CalibrationCell.objects.bulk_create(new)
            CalibrationCell.objects.bulk_update(upd, ["n", "hits"])
            Prediction.all_objects.filter(id__in=[p.id for p in preds]).update(calibrated=True)
        cache.delete(CACHE_KEY)
        return len(preds)
    finally:
        cache.delete(FOLD_LOCK)


def stats_from_cells():
    """The CalibrationCell totals in build_stats' shape."""
    from .models import CalibrationCell
    stats = {}
    for c in CalibrationCell.objects.all():
        s = stats.setdefault(c.cls, {"n": 0, "hits": 0, "bins": {}, "lg": {}})
        if c.league_key:
            s["lg"].setdefault(c.league_key, {})[c.bin] = [c.n, c.hits]
        else:
            s["bins"][c.bin] = [c.n, c.hits]
            s["n"] += c.n
            s["hits"] += c.hits
    return stats


def load_stats(force=False):
    """Calibration stats: every finished match ever imported, kept as
    permanent totals (see fold_finished), cached for a few hours."""
    folded = fold_finished()
    if not force and not folded:
        cached = cache.get(CACHE_KEY)
        if cached is not None:
            return cached
    stats = stats_from_cells()
    cache.set(CACHE_KEY, stats, CACHE_SECONDS)
    return stats
