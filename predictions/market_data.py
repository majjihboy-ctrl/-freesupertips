"""Pulls per-match market data from the Bzzoiro API (free tier) that the
multibet pages need beyond the predictions feed:

* final corner counts   -> GET /api/v2/events/{id}/stats/   (corners legs can be graded)
* consensus bookmaker odds -> GET /api/v2/events/{id}/odds/ (real prices for legs)

Everything here is best-effort: a failed or empty response just leaves the
field unset, and the callers fall back (corner legs stay "unverified", legs
are priced from the model probability instead of the market).
"""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta, timezone as dt_timezone

from django.db.models import Q
from django.db.models import Exists, OuterRef
from django.utils import timezone

from .models import Match, Prediction

API_BASE = "https://sports.bzzoiro.com/api/v2"
WORKERS = 8
REQUEST_TIMEOUT = 10

# Odds keys served by /events/{id}/odds/ (the documented full set of eleven).
ODDS_KEYS = (
    "home_win", "draw", "away_win",
    "over_15_goals", "over_25_goals", "over_35_goals",
    "under_15_goals", "under_25_goals", "under_35_goals",
    "btts_yes", "btts_no",
)


# --------------------------------------------------------------------------
# Parsing (pure)
# --------------------------------------------------------------------------

def _int_or_none(value):
    try:
        if value is None or isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def extract_corners(stats_payload):
    """/events/{id}/stats/ payload -> (home_corners, away_corners) or None.

    `corner_kicks` is always present per side but is null when the match
    didn't report it -- None is returned unless BOTH sides are known."""
    stats = (stats_payload or {}).get("stats") or {}
    home = _int_or_none((stats.get("home") or {}).get("corner_kicks"))
    away = _int_or_none((stats.get("away") or {}).get("corner_kicks"))
    if home is None or away is None:
        return None
    return home, away


def extract_consensus_odds(odds_payload):
    """/events/{id}/odds/ payload -> {key: decimal odds} for quoted markets
    (null / non-positive prices are dropped), or None if nothing is quoted."""
    odds = (odds_payload or {}).get("odds") or {}
    out = {}
    for key in ODDS_KEYS:
        try:
            value = float(odds.get(key))
        except (TypeError, ValueError):
            continue
        if value > 1.0:
            out[key] = value
    return out or None


_OU_RE = re.compile(r"(Over|Under) (\d)\.(\d) Goals")
_CORNERS_RE = re.compile(r"Corners (Over|Under) (\d+)\.5")


def odds_key_for_leg(market_type, label):
    """Our (market_type, label) -> the /odds/ key that prices it, or None
    when the free consensus feed doesn't quote that selection (draw no bet,
    corners, ...), in which case the leg is priced from the model."""
    if market_type == "match_result":
        return {"Home Win": "home_win", "Draw": "draw", "Away Win": "away_win"}.get(label)
    if market_type == "btts":
        return {"BTTS: Yes": "btts_yes", "BTTS: No": "btts_no"}.get(label)
    if market_type == "over_under":
        m = _OU_RE.fullmatch(label)
        if m:
            key = f"{m.group(1).lower()}_{m.group(2)}{m.group(3)}_goals"
            return key if key in ODDS_KEYS else None
    if market_type == "corners":
        m = _CORNERS_RE.fullmatch(label or "")
        if m:
            return f"corners_{m.group(1).lower()}_{m.group(2)}5"
    return None


def pick_odds_key(market_type, label, home, away):
    """Odds key for any published pick, including the ones whose label carries
    team names (double chance, draw no bet)."""
    key = odds_key_for_leg(market_type, label)
    if key or market_type not in ("double_chance", "draw_no_bet"):
        return key
    from .pick_engine import selection_class
    cls = selection_class(market_type, label, home, away)
    return {"dc:home_draw": "dc_1x", "dc:away_draw": "dc_x2", "dc:home_away": "dc_12",
            "dnb:home": "dnb_home", "dnb:away": "dnb_away"}.get(cls)


def market_odds_for_leg(match_odds, market_type, label):
    """Consensus price for a selection from a Match.market_odds blob, or None."""
    key = odds_key_for_leg(market_type, label)
    if not key or not match_odds:
        return None
    try:
        value = float((match_odds.get("odds") or match_odds).get(key))
    except (TypeError, ValueError, AttributeError):
        return None
    return value if value > 1.0 else None


def _price(blob, key, part="odds"):
    try:
        value = float(((blob or {}).get(part) or {}).get(key))
    except (TypeError, ValueError, AttributeError):
        return None
    return value if value > 1.0 else None


def price_for_pick(match_odds, market_type, label, home, away, part="odds"):
    """Decimal price for a published pick from a Match.market_odds blob.
    part="odds" is the latest pre-match price, part="close" the official
    closing price (falls back to the latest pre-match price).

    Double chance and draw no bet use Bzzoiro's own consensus quote when it
    exists; otherwise they are derived from the 1X2 prices:
        double chance A or B = 1 / (1/A + 1/B)
        draw no bet  X       = X * (1 - 1/Draw)"""
    if not match_odds:
        return None
    if part == "close":
        return (price_for_pick(match_odds, market_type, label, home, away, "close_only")
                or price_for_pick(match_odds, market_type, label, home, away, "odds"))
    part = "close" if part == "close_only" else part
    if part == "odds" and "odds" not in match_odds:  # legacy flat blob
        match_odds = {"odds": match_odds}
    key = pick_odds_key(market_type, label, home, away)
    direct = _price(match_odds, key, part) if key else None
    if direct or market_type not in ("double_chance", "draw_no_bet"):
        return direct
    get = lambda k: _price(match_odds, k, part)
    h, d, a = get("home_win"), get("draw"), get("away_win")
    pair = {"dc_1x": (h, d), "dc_x2": (a, d), "dc_12": (h, a)}.get(key)
    if pair:
        x, y = pair
        return round(1.0 / (1.0 / x + 1.0 / y), 2) if x and y else None
    if key in ("dnb_home", "dnb_away"):
        x = h if key == "dnb_home" else a
        return round(x * (1.0 - 1.0 / d), 2) if x and d else None
    return None


# Groups of prices that together cover every outcome, for removing the
# bookmaker margin ("de-vigging").
_COMPLEMENTS = [
    ("home_win", "draw", "away_win"),
    ("over_15_goals", "under_15_goals"), ("over_25_goals", "under_25_goals"),
    ("over_35_goals", "under_35_goals"), ("btts_yes", "btts_no"),
    ("corners_over_85", "corners_under_85"), ("corners_over_95", "corners_under_95"),
    ("corners_over_105", "corners_under_105"),
]


def fair_probability(match_odds, key):
    """Market probability (0-100) for one odds key with the margin removed,
    or None. Double chance / draw no bet come from the de-vigged 1X2."""
    if not match_odds or not key:
        return None
    for group in _COMPLEMENTS:
        if key in group:
            prices = [_price(match_odds, k) for k in group]
            if not all(prices):
                return None
            inv = [1.0 / p for p in prices]
            return inv[group.index(key)] / sum(inv) * 100.0
    one_x_two = [fair_probability(match_odds, k) for k in ("home_win", "draw", "away_win")]
    if not all(one_x_two):
        return None
    h, d, a = one_x_two
    return {"dc_1x": h + d, "dc_x2": a + d, "dc_12": h + a,
            "dnb_home": h / (h + a) * 100.0, "dnb_away": a / (h + a) * 100.0}.get(key)


def stamp_pick_prices(match_ids=None):
    """Record the market price of each upcoming published pick the first
    time one is available, and again whenever the pick itself changed.
    Returns how many predictions were stamped."""
    from decimal import Decimal
    qs = (Prediction.all_objects
          .filter(source="bzzoiro", match__kickoff__gt=timezone.now())
          .exclude(match__market_odds__isnull=True)
          .select_related("match__home_team", "match__away_team"))
    if match_ids is not None:
        qs = qs.filter(match_id__in=list(match_ids))
    stamped = []
    for p in qs:
        if p.pick_price is not None and p.pick_price_label == p.prediction:
            continue
        price = price_for_pick(p.match.market_odds, p.market_type, p.prediction,
                               p.match.home_team.name, p.match.away_team.name)
        if p.pick_price_label != p.prediction:
            p.pick_price = None
        if price:
            p.pick_price = Decimal(str(round(price, 2)))
        p.pick_price_label = p.prediction if price else ""
        stamped.append(p)
    if stamped:
        Prediction.all_objects.bulk_update(stamped, ["pick_price", "pick_price_label"])
    return sum(1 for p in stamped if p.pick_price is not None)


# --------------------------------------------------------------------------
# Network (best-effort)
# --------------------------------------------------------------------------

def _get_json(session, url):
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            return None
        return resp.json()
    except Exception:
        return None


def _run_parallel(fetch, items, budget_seconds):
    """Run fetch(item) over items with a thread pool, stopping new work once
    the time budget is spent. Returns [(item, result), ...] for finished work."""
    deadline = time.monotonic() + budget_seconds
    results = []

    def guarded(item):
        if time.monotonic() > deadline:
            return item, None
        return item, fetch(item)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for item, result in pool.map(guarded, items):
            results.append((item, result))
    return results


def sync_corners(session, budget_seconds=20, limit=60):
    """Fill home/away corners for recently finished matches that sit in a
    saved corners multibet. Returns how many matches were updated."""
    since = timezone.now() - timedelta(days=14)
    matches = list(
        Match.objects.filter(
            status="finished", kickoff__gte=since, home_corners__isnull=True,
        ).filter(
            Q(multibet_legs__market_type="corners") | Q(predictions__market_type="corners")
        ).exclude(external_id__isnull=True).distinct().order_by("-kickoff")[:limit]
    )
    if not matches:
        return 0

    results = _run_parallel(
        lambda m: extract_corners(_get_json(session, f"{API_BASE}/events/{m.external_id}/stats/")),
        matches, budget_seconds,
    )
    updated = []
    for match, corners in results:
        if corners:
            match.home_corners, match.away_corners = corners
            updated.append(match)
    if updated:
        Match.objects.bulk_update(updated, ["home_corners", "away_corners"])
    return len(updated)


# --------------------------------------------------------------------------
# Odds: market-wide sweeps of /odds/ (consensus rows on the free plan)
# --------------------------------------------------------------------------

SWEEP_MARKETS = ("1x2", "over_under_15", "over_under_25", "over_under_35", "btts",
                 "double_chance", "draw_no_bet", "total_corners")
SWEEP_KEY = "odds-sweep-since-v1"
SWEEP_LOCK = "odds-sweep-lock"
_OUTCOME_KEYS = {
    "1x2": {"HOME": "home_win", "DRAW": "draw", "AWAY": "away_win"},
    "btts": {"yes": "btts_yes", "no": "btts_no"},
    "double_chance": {"1X": "dc_1x", "X2": "dc_x2", "12": "dc_12"},
    "draw_no_bet": {"HOME": "dnb_home", "AWAY": "dnb_away"},
}


def row_key(row):
    """One /odds/ row -> our odds key (e.g. "over_25_goals", "dc_1x",
    "corners_over_95"), or None for lines we don't use."""
    market, outcome = row.get("market"), row.get("outcome")
    if market in _OUTCOME_KEYS:
        return _OUTCOME_KEYS[market].get(outcome)
    if market and market.startswith("over_under_") and outcome in ("over", "under"):
        line = market.rsplit("_", 1)[-1]
        key = f"{outcome}_{line}_goals"
        return key if key in ODDS_KEYS else None
    if market == "total_corners" and outcome in ("over", "under"):
        try:
            line = float(row.get("line"))
        except (TypeError, ValueError):
            return None
        if line in (8.5, 9.5, 10.5):
            return f"corners_{outcome}_{int(line)}5"
    return None


def _walk(session, market, since, deadline):
    """All rows of one market changed since `since` (cursor pagination).
    Returns (rows, finished)."""
    params = {"market": market, "limit": 200, "cursor": ""}
    if since:
        params["updated_after"] = since
    url, rows = f"{API_BASE}/odds/", []
    while url:
        if time.monotonic() > deadline:
            return rows, False
        try:
            resp = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
        except Exception:
            return rows, False
        if resp.status_code != 200:
            return rows, False
        payload = resp.json()
        rows.extend(payload.get("results") or [])
        url, params = payload.get("next"), None
    return rows, True


def apply_odds_rows(rows, now=None):
    """Merge /odds/ rows into Match.market_odds. Before kickoff the current,
    opening, movement and bookmaker-count fields are kept; the official
    closing price is kept whenever it is present. Returns updated match ids."""
    now = now or timezone.now()
    by_event = {}
    for row in rows:
        key = row_key(row)
        if key and row.get("event_id") is not None:
            by_event.setdefault(str(row["event_id"]), []).append((key, row))
    if not by_event:
        return []
    stamp = now.isoformat()
    updated = []
    for match in Match.objects.filter(external_id__in=list(by_event)):
        blob = dict(match.market_odds or {})
        if blob and "odds" not in blob:  # legacy flat blob
            blob = {"odds": blob}
        for part in ("odds", "open", "close", "move", "books"):
            blob[part] = dict(blob.get(part) or {})
        pre_match = match.kickoff > now
        changed = False
        for key, row in by_event[str(match.external_id)]:
            if pre_match:
                try:
                    price = float(row.get("decimal_odds"))
                except (TypeError, ValueError):
                    price = None
                if price and price > 1.0:
                    blob["odds"][key] = price
                    changed = True
                if row.get("opening_decimal_odds"):
                    blob["open"][key] = float(row["opening_decimal_odds"])
                blob["move"][key] = row.get("movement") or ""
                if row.get("bookmaker_count") is not None:
                    blob["books"][key] = int(row["bookmaker_count"])
            if row.get("closing_decimal_odds"):
                blob["close"][key] = float(row["closing_decimal_odds"])
                changed = True
        if changed:
            if pre_match:
                blob["fetched_at"] = stamp
            match.market_odds = blob
            updated.append(match)
    if updated:
        Match.objects.bulk_update(updated, ["market_odds"])
    return [m.id for m in updated]


def sweep_odds(session, budget_seconds=20, full=False):
    """One sweep over every market we use: only lines changed since the last
    complete sweep (or, the first time / with full=True, everything observed
    in the last 48 hours). A handful of requests instead of one per match.
    Returns (match ids updated, complete)."""
    from django.core.cache import cache
    if not cache.add(SWEEP_LOCK, 1, max(30, budget_seconds + 15)):
        return [], False
    try:
        started = timezone.now().astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        since = None if full else cache.get(SWEEP_KEY)
        # A full walk leaves corners out: five lines x two sides per match make
        # it the biggest market by far. New and moving corner lines still
        # arrive through the change-only sweeps.
        markets = [m for m in SWEEP_MARKETS if since or m != "total_corners"]
        deadline = time.monotonic() + budget_seconds
        with ThreadPoolExecutor(max_workers=len(markets)) as pool:
            results = list(pool.map(lambda mk: _walk(session, mk, since, deadline), markets))
        rows = [r for chunk, _ok in results for r in chunk]
        complete = all(ok for _chunk, ok in results)
        ids = apply_odds_rows(rows)
        # A full walk that ran out of time still moves the marker on, so the
        # next runs ask for changes only instead of repeating the full walk;
        # the daily full snapshot and the per-match back-fill cover the rest.
        if complete or since is None:
            cache.set(SWEEP_KEY, started, 3 * 86400)
        return ids, complete
    finally:
        cache.delete(SWEEP_LOCK)


def backfill_odds(session, budget_seconds=8, horizon_hours=36, limit=80):
    """Per-match fallback for games close to kickoff that the sweeps have not
    priced at all (e.g. a fixture added after the last full sweep)."""
    now = timezone.now()
    matches = [
        m for m in Match.objects.filter(
            status="scheduled", kickoff__gt=now, kickoff__lt=now + timedelta(hours=horizon_hours),
        ).exclude(external_id__isnull=True)
        .annotate(tipped=Exists(Prediction.all_objects.filter(source="bzzoiro", match_id=OuterRef("pk"))))
        .order_by("-tipped", "kickoff")[:limit * 3]
        if not ((m.market_odds or {}).get("odds"))
    ][:limit]
    if not matches:
        return []
    results = _run_parallel(
        lambda m: extract_consensus_odds(_get_json(session, f"{API_BASE}/events/{m.external_id}/odds/")),
        matches, budget_seconds,
    )
    stamp = now.isoformat()
    updated = []
    for match, odds in results:
        if odds:
            blob = dict(match.market_odds or {})
            blob["odds"] = dict(blob.get("odds") or {}, **odds)
            blob["fetched_at"] = stamp
            match.market_odds = blob
            updated.append(match)
    if updated:
        Match.objects.bulk_update(updated, ["market_odds"])
    return [m.id for m in updated]


def sync_odds(session, budget_seconds=25, full=False):
    """Sweep, back-fill near-kickoff gaps, re-stamp pick prices and re-check
    which tips to hold back. Returns how many matches got new prices."""
    from . import bzz_api, pick_holds
    ids, _complete = sweep_odds(session, budget_seconds=max(5, budget_seconds - 8), full=full)
    if bzz_api.allow("extra"):
        ids += backfill_odds(session, budget_seconds=min(8, budget_seconds))
    if ids:
        stamp_pick_prices(ids)
    pick_holds.evaluate_holds()
    return len(set(ids))


# --------------------------------------------------------------------------
# Live scores (free tier: GET /events/live/, server-cached ~10-30s upstream)
# --------------------------------------------------------------------------

def parse_live_event(item):
    """One item of /events/live/ -> {"id", "home", "away", "minute", "period"}
    or None when it has no usable id / score. Scores are regulation time only
    (extra time and shoot-outs arrive in separate fields we ignore)."""
    if not isinstance(item, dict):
        return None
    event_id = item.get("id", item.get("event_id"))
    home = _int_or_none(item.get("home_score"))
    away = _int_or_none(item.get("away_score"))
    if event_id is None or home is None or away is None:
        return None
    return {
        "id": str(event_id),
        "home": home,
        "away": away,
        "minute": item.get("current_minute"),
        "period": item.get("period") or item.get("status"),
    }


def fetch_live_events(session, max_pages=3, stats=None, raw_sample=None):
    """All currently live events as parsed dicts keyed by event id.
    Returns None if the API could not be reached (callers keep what they had).

    Optional diagnostics: `stats` (dict) receives raw_count / parsed_count;
    `raw_sample` (list) receives the first raw item, so an admin can see the
    real field names when parsing doesn't match."""
    url = f"{API_BASE}/events/live/"
    out = {}
    raw_count = 0
    for _ in range(max_pages):
        payload = _get_json(session, url)
        if payload is None:
            if not out and not raw_count:
                return None
            break
        items = payload if isinstance(payload, list) else (payload.get("results") or [])
        for item in items:
            raw_count += 1
            if raw_sample is not None and not raw_sample:
                raw_sample.append(item)
            parsed = parse_live_event(item)
            if parsed:
                out[parsed["id"]] = parsed
        url = None if isinstance(payload, list) else payload.get("next")
        if not url:
            break
    if stats is not None:
        stats["raw_count"] = raw_count
        stats["parsed_count"] = len(out)
    return out


def fetch_recent_events(session, date_from, date_to, max_pages=5):
    """Events between two dates from /events/ (paginated via `next`), as raw
    dicts with status + scores. Returns [] on any failure."""
    url = f"{API_BASE}/events/"
    params = {"date_from": date_from.isoformat(), "date_to": date_to.isoformat(), "limit": 100}
    out = []
    for _ in range(max_pages):
        try:
            resp = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                break
            payload = resp.json()
        except Exception:
            break
        params = None  # `next` already carries them
        out.extend(payload.get("results") or [] if isinstance(payload, dict) else payload or [])
        url = payload.get("next") if isinstance(payload, dict) else None
        if not url:
            break
    return out
