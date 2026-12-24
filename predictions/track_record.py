"""One definition of "the record", used by every page that quotes one.

Before this module the homepage, Results and /predictions/ each ran their own
query: different row caps (500 vs 200), different windows (30 vs 45 days) and,
on /predictions/, every selection above the floor (about 1.85 per match, many of
them correlated double-chance lines). Same site, three unrelated percentages.

Definition, everywhere:
  * a TIP is the one pick published for a match (the stored model Prediction);
  * it is graded after full time against the final score;
  * pushes (a draw-no-bet on a draw) are void and counted in neither column;
  * corners are excluded (no stored ground truth);
  * the window is the last DAYS days of kick-offs, with no row cap;
  * a CALL is a tip whose published (calibrated) probability is at least the
    calls floor, so the 80%+ record is a subset of the tip record, never a
    different population.
"""
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from . import calls as call_rules

DAYS = 30
CACHE_SECONDS = 600
MARKET_LABELS = {
    "match_result": "1X2", "btts": "BTTS", "over_under": "Over/Under",
    "draw_no_bet": "Draw No Bet", "double_chance": "Double Chance",
    "score": "Correct Score", "other": "Other",
}


def graded_tips(days=DAYS):
    """[(prediction, hit)] for finished matches in the window, newest first.
    hit is True, False, or None for a void push. No row cap."""
    from .models import Prediction
    from .views import _grade_prediction

    now = timezone.now()
    since = now - timedelta(days=days)
    qs = (Prediction.objects
          .filter(source="bzzoiro", match__status="finished", match__kickoff__gte=since,
                  match__kickoff__lte=now,   # a "result" dated ahead is bad data
                  match__home_score__isnull=False, match__away_score__isnull=False)
          .exclude(market_type="corners")
          .select_related("match", "match__league", "match__home_team", "match__away_team")
          .order_by("-match__kickoff"))
    out = []
    for p in qs:
        actual, hit = _grade_prediction(p, p.match.home_score, p.match.away_score)
        p.actual_result, p.was_hit = actual, hit
        out.append((p, hit))
    return out


def _bucket(rows):
    hits = sum(1 for _p, h in rows if h is True)
    losses = sum(1 for _p, h in rows if h is False)
    voids = sum(1 for _p, h in rows if h is None)
    total = hits + losses
    return {"hits": hits, "losses": losses, "total": total, "voids": voids,
            "rate": round(hits / total * 100, 1) if total else None,
            "pct": round(hits / total * 100) if total else None}


def _level_records(rows):
    """Record per risk level, over every tip shown on the same matches."""
    from . import bigger_odds, pick_engine
    by_level = {key: [] for key, _name in bigger_odds.LEVELS}
    for p, hit in rows:
        by_level[bigger_odds.level_for(p.confidence)].append((p, hit))
        home, away = p.match.home_team.name, p.match.away_team.name
        for prefix in ("alt", "big"):
            label = getattr(p, f"{prefix}_label")
            if not label:
                continue
            cls = pick_engine.selection_class(getattr(p, f"{prefix}_market_type"), label, home, away)
            by_level[bigger_odds.level_for(getattr(p, f"{prefix}_confidence"))].append(
                (p, pick_engine.grade_class(cls, p.match.home_score, p.match.away_score)))
    return [dict(_bucket(by_level[key]), key=key, label=name) for key, name in bigger_odds.LEVELS]


def summary(days=DAYS):
    """The record, computed once and cached. Keys: tips, calls, by_market, days, floor."""
    floor = call_rules.min_confidence()
    key = f"track_record_v5_{days}_{int(floor)}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    rows = graded_tips(days)
    by_market = {}
    for p, hit in rows:
        if hit is None:
            continue
        b = by_market.setdefault(p.market_type or "other", {"hits": 0, "total": 0})
        b["total"] += 1
        b["hits"] += 1 if hit else 0
    market_stats = [{
        "key": k, "label": MARKET_LABELS.get(k, k.replace("_", " ").title()),
        "hits": v["hits"], "total": v["total"],
        "hit_rate": round(v["hits"] / v["total"] * 100) if v["total"] else None,
    } for k, v in sorted(by_market.items(), key=lambda kv: -kv[1]["total"])]
    out = {
        "days": days, "floor": int(floor),
        "tips": _bucket(rows),
        "calls": _bucket([(p, h) for p, h in rows if (p.confidence or 0) >= floor]),
        "by_market": market_stats,
        "levels": _level_records(rows),
        "latest": [p for p, _h in rows[:200]],
        "tip_count": len(rows),
    }
    cache.set(key, out, CACHE_SECONDS)
    return out
