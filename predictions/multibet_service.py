"""Multibet building, saving, grading and history.

* build_multibets()   -> fresh multibets from the day's model picks
* get_multibets()     -> the saved multibets for a (day, tab), creating the
                          snapshot on first use; past days without a snapshot
                          are reconstructed from that day's pre-match data
* settle_*()          -> grade legs / multibets against final scores
* record_for_days()   -> won / lost tallies for the results summary
"""
import re
from datetime import datetime, timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from .market_data import market_odds_for_leg, price_for_pick
from .market_picks import extract_family_selections, extract_market_candidates, is_credible_price
from .models import Multibet, MultibetLeg, Prediction
from .multibets import assemble_multibets, assemble_targeted
from .multibet_tiers import TIERS, assemble_tier, WORTH_PLAYING_MARGIN
from .multibet_big import TIERS as BIG_TIERS, assemble as assemble_big
from .multibet_small import TIERS as SMALL_TIERS, assemble as assemble_small
from . import pick_engine

ACCA_MIN_CONFIDENCE = 55
HISTORY_DAYS = 14  # how far back the page lets people browse / reconstruct
RECORD_DAYS = 60   # the public results list; matches are deleted after 90 days

# Page tabs: short slips only (see multibet_small.py). The third value is None
# because a tab mixes markets.
TABS = [(slug, spec["label"], None) for slug, spec in SMALL_TIERS.items()]
DEFAULT_TAB = "double"

# Retired tabs. They are no longer built or shown, but their saved rows still
# grade and appear in admin history.
LEGACY_TABS = [
    *((slug, spec["label"], None) for slug, spec in BIG_TIERS.items()),
    ("banker", "Banker", None),
    ("standard", "Standard", None),
    ("longshot", "Long shot", None),
    ("mix", "Mix", None),
    ("1x2", "1X2", "match_result"),
    ("gg", "GG (BTTS)", "btts"),
    ("goals", "Goals O/U", "over_under"),
    ("corners", "Corners", "corners"),
    ("dnb", "Draw No Bet", "draw_no_bet"),
    ("dc", "Double Chance", "double_chance"),
    ("mega", "Mega", None),
]

# "Mega": one long accumulator that combines every other market (1X2, GG,
# goals, corners, draw no bet, double chance), aimed at combined odds near 222
# with up to 30 selections. Every leg is held to the same 1.4 ceiling as the
# other tabs, so it only exists on days with enough safe picks (nothing is
# forced: an empty Mega tab is fine). Raise "max_leg_odds" to allow longer
# prices, or lower "max_legs" to shorten it.
MEGA = {"min_odds": 200.0, "max_odds": 250.0, "target_odds": 222.64,
        "target_legs": 24, "max_legs": 30, "count": 3, "min_confidence": 50,
        "max_leg_odds": 1.4}
TAB_MARKET = {slug: market for slug, _label, market in TABS + LEGACY_TABS}
TAB_LABEL = {slug: label for slug, label, _market in TABS + LEGACY_TABS}

_NOT_PLAYED = {"postponed", "cancelled", "canceled", "abandoned"}


# --------------------------------------------------------------------------
# Grading
# --------------------------------------------------------------------------

def grade_selection(market_type, label, home_score, away_score, home_name, away_name,
                    corners_total=None):
    """-> "won" | "lost" | "void" | "unverified" for a finished match.

    "void" is a Draw No Bet on a draw (stake returned); "unverified" is
    anything we hold no ground truth for (corners when the API never
    reported the match's corner count).
    """
    if market_type == "corners":
        m = re.search(r"Corners Over ([\d.]+)", label)
        if corners_total is None or not m:
            return "unverified"
        return "won" if corners_total > float(m.group(1)) else "lost"

    if market_type == "btts":
        both = home_score > 0 and away_score > 0
        return "won" if (label == "BTTS: Yes") == both else "lost"

    if market_type == "over_under":
        m = re.search(r"(Over|Under) ([\d.]+) Goals", label)
        if not m:
            return "unverified"
        total, line = home_score + away_score, float(m.group(2))
        if m.group(1) == "Over":
            return "won" if total > line else "lost"
        return "won" if total < line else "lost"

    if market_type == "double_chance":
        if label == f"Double Chance: {home_name} or Draw":
            return "won" if home_score >= away_score else "lost"
        if label == f"Double Chance: {away_name} or Draw":
            return "won" if away_score >= home_score else "lost"
        if label == f"Double Chance: {home_name} or {away_name}":
            return "won" if home_score != away_score else "lost"
        return "unverified"

    if market_type == "draw_no_bet":
        if home_score == away_score:
            return "void"
        winner = home_name if home_score > away_score else away_name
        return "won" if label == f"Draw No Bet: {winner}" else "lost"

    # match_result (default)
    actual = "Home Win" if home_score > away_score else "Away Win" if home_score < away_score else "Draw"
    return "won" if label == actual else "lost"


def settle_leg(leg):
    """-> "won" | "lost" | "void" | "unverified" | "pending" for a saved leg."""
    match = leg.match
    if match.status in _NOT_PLAYED:
        return "void"
    if match.status != "finished" or match.home_score is None or match.away_score is None:
        return "pending"
    corners_total = None
    if match.home_corners is not None and match.away_corners is not None:
        corners_total = match.home_corners + match.away_corners
    return grade_selection(
        leg.market_type, leg.label, match.home_score, match.away_score,
        str(match.home_team), str(match.away_team), corners_total,
    )


def live_leg_state(market_type, label, home_score, away_score, home_name, away_name):
    """Provisional state of a leg while the match is in play:

      "won" / "lost"   locked in -- the score can no longer change the outcome
                       (an Over line already cleared, an Under line already
                       broken, BTTS Yes once both have scored, BTTS No once
                       they have)
      "winning" / "losing"   would win / lose if the match ended now
      "level"          would be void now (draw no bet while level)
      "unknown"        can't be tracked live (corners)
    """
    base = grade_selection(market_type, label, home_score, away_score, home_name, away_name)
    if base == "unverified":
        return "unknown"
    if base == "void":
        return "level"

    locked = False
    if market_type == "over_under":
        if label.startswith("Over"):
            locked = base == "won"
        elif label.startswith("Under"):
            locked = base == "lost"
    elif market_type == "btts":
        if label == "BTTS: Yes":
            locked = base == "won"
        elif label == "BTTS: No":
            locked = base == "lost"

    if locked:
        return base
    return "winning" if base == "won" else "losing"


def settle_multibet(leg_states):
    """Combine leg states -> "won" | "lost" | "pending" | "unverified" | "void".

    One lost leg loses the multibet immediately, even while other games are
    still to be played. Void legs drop out (like a bookmaker would)."""
    if "lost" in leg_states:
        return "lost"
    if "pending" in leg_states:
        return "pending"
    if "unverified" in leg_states:
        return "unverified"
    if "won" in leg_states:
        return "won"
    return "void"


def slip_profit(legs):
    """Profit on a 1-unit stake from [(leg state, odds)], or None while the slip
    is unsettled. A void leg counts as odds 1.00, as a bookmaker pays it."""
    status = settle_multibet([state for state, _odds in legs])
    if status == "lost":
        return -1.0
    if status not in ("won", "void"):
        return None
    paid = 1.0
    for state, odds in legs:
        if state == "won":
            paid *= float(odds)
    return round(paid - 1.0, 2)


# --------------------------------------------------------------------------
# Building
# --------------------------------------------------------------------------

def _day_bounds(day):
    start = timezone.make_aware(datetime.combine(day, datetime.min.time()))
    return start, start + timedelta(days=1)


def assemble_tab(tab, qs, stats):
    """Slips for one tab: every gradable selection with its CALIBRATED
    probability and, where the feed has one, its bookmaker price, handed to
    the tab's own builder."""
    strict = tab in BIG_TIERS or tab in SMALL_TIERS
    seen_matches, options = set(), []
    for prediction in qs:
        if prediction.match_id in seen_matches:
            continue
        seen_matches.add(prediction.match_id)
        match = prediction.match
        home, away = match.home_team, match.away_team
        for mtype, label, _raw, prob, cls in pick_engine.calibrated_selections(
                prediction.markets, str(home), str(away), stats,
                match.league_id if strict else None):
            if mtype == "double_chance" or (cls == "btts:no" and not strict):
                continue
            if strict and pick_engine.xg_conflict(cls, prediction.markets):
                continue
            base = pick_engine.everyday_rate(cls, stats)
            option = {
                "match_id": prediction.match_id, "match": match, "league_id": match.league_id,
                "market_type": mtype, "label": label,
                "probability": prob,
                # information over the selection's everyday hit rate (0 until we have history)
                "bits": pick_engine.info_bits(prob, base) if base is not None else 0.0,
                "kickoff": match.kickoff,
            }
            price = price_for_pick(match.market_odds, mtype, label, str(home), str(away))
            if price and not is_credible_price(prob, price):
                continue  # model and market disagree too much: likely bad data, keep it off slips
            if price:
                option["odds"], option["odds_source"] = price, "market"
            options.append(option)
    if tab in SMALL_TIERS:
        return assemble_small(options, tab)
    return assemble_big(options, tab) if tab in BIG_TIERS else assemble_tier(options, tab)


def build_multibets(market_type=None, day=None, upcoming_only=True, tab=None):
    """Fresh multibets for `day` (default today). With upcoming_only=True only
    matches that are still "scheduled" are used (the live page); with False
    every match of the day that was actually due to be played is used (used to
    reconstruct past days)."""
    day = day or timezone.localdate()
    start, end = _day_bounds(day)
    # The default manager hides held tips (pick_holds.py): a match whose page
    # says "No tip" must not turn up on a slip.
    qs = Prediction.objects.filter(
        source="bzzoiro", match__kickoff__gte=start, match__kickoff__lt=end,
    ).select_related("match", "match__home_team", "match__away_team")
    if upcoming_only:
        qs = qs.filter(match__status="scheduled")
        if tab in SMALL_TIERS:
            # The status can lag behind the clock, and the public record must
            # never hold a slip built around a game already being played.
            qs = qs.filter(match__kickoff__gt=timezone.now())
    else:
        qs = qs.exclude(match__status__in=list(_NOT_PLAYED))

    if tab in TIERS or tab in BIG_TIERS or tab in SMALL_TIERS:
        return assemble_tab(tab, qs, pick_engine.load_stats())

    seen_matches = set()
    options = []
    for prediction in qs:
        if prediction.match_id in seen_matches:
            continue  # one prediction row per match is enough
        seen_matches.add(prediction.match_id)
        home, away = prediction.match.home_team, prediction.match.away_team
        if tab == "mega":
            # every market, one leg per match (the builder never reuses a match)
            candidates = [c for c in extract_market_candidates(prediction.markets, home, away)
                          if c[2] >= MEGA["min_confidence"]]
        elif market_type is None:
            candidates = [c for c in extract_market_candidates(prediction.markets, home, away)
                          if c[2] >= ACCA_MIN_CONFIDENCE]
        else:
            candidates = [c for c in extract_family_selections(prediction.markets, home, away)
                          if c[0] == market_type and c[2] >= ACCA_MIN_CONFIDENCE]
        for mtype, label, prob in candidates:
            option = {
                "match_id": prediction.match_id,
                "match": prediction.match,
                "market_type": mtype,
                "label": label,
                "probability": prob,
                "kickoff": prediction.match.kickoff,
            }
            # Real bookmaker consensus price where the free feed quotes this
            # selection (1X2, goals lines, BTTS); otherwise the model-implied
            # price is used by assemble_multibets.
            market_price = market_odds_for_leg(prediction.match.market_odds, mtype, label)
            if market_price and not is_credible_price(prob, market_price):
                continue  # likely bad data, keep it off slips
            if market_price:
                option["odds"] = market_price
                option["odds_source"] = "market"
            options.append(option)
    if tab == "mega":
        return assemble_targeted(
            options, count=MEGA["count"], min_odds=MEGA["min_odds"], max_odds=MEGA["max_odds"],
            target_odds=MEGA["target_odds"], target_legs=MEGA["target_legs"],
            max_leg_odds=MEGA["max_leg_odds"], max_legs=MEGA["max_legs"],
        )
    return assemble_multibets(options)


# --------------------------------------------------------------------------
# Saving / loading
# --------------------------------------------------------------------------

def _signature(multibets):
    return sorted(
        tuple(sorted((leg["match_id"], leg["label"], round(float(leg["odds"]), 2)) for leg in mb["legs"]))
        for mb in multibets
    )


def _saved_signature(rows):
    return sorted(
        tuple(sorted((leg.match_id, leg.label, round(float(leg.odds), 2)) for leg in mb.legs.all()))
        for mb in rows
    )


def _save(day, tab, built, source):
    try:
        _save_rows(day, tab, built, source)
    except IntegrityError:
        # Two requests built the same (day, tab) at the same moment and the
        # other one saved first (unique day/tab/number). Theirs is as good as
        # ours, so keep it -- callers re-read the rows right after saving.
        return False
    return True


def _save_rows(day, tab, built, source):
    with transaction.atomic():
        Multibet.objects.filter(day=day, tab=tab).delete()
        for mb in built:
            row = Multibet.objects.create(
                day=day, tab=tab, number=mb["number"], combined_odds=mb["combined_odds"],
                combined_probability=mb["combined_probability"], source=source,
            )
            MultibetLeg.objects.bulk_create([
                MultibetLeg(
                    multibet=row, match_id=leg["match_id"], market_type=leg["market_type"],
                    label=leg["label"], probability=leg["probability"],
                    odds=leg["odds"], odds_source=leg.get("odds_source", "model"), position=i,
                )
                for i, leg in enumerate(mb["legs"])
            ])


def _load(day, tab):
    return list(
        Multibet.objects.filter(day=day, tab=tab).prefetch_related(
            "legs", "legs__match", "legs__match__home_team", "legs__match__away_team",
            "legs__match__league",
        ).order_by("number")
    )


def rebuild_today():
    """Admin tool: replace today's saved multibets, for every tab, with fresh
    ones built under the CURRENT rules. Only matches that have not kicked off
    are used (a slip is never rebuilt around games already played). A slip
    whose first game has started stays: it counts in the public record, and
    swapping it could hide a loss. Returns {tab: count}."""
    today = timezone.localdate()
    counts = {}
    for slug, _label, market in TABS:
        rows = _load(today, slug)
        if _started(rows):
            counts[slug] = len(rows)
            continue
        built = build_multibets(market, day=today, upcoming_only=True, tab=slug)
        _save(today, slug, built, "live")
        counts[slug] = len(_load(today, slug))
    return counts


def _started(rows):
    now = timezone.now()
    return any(leg.match.kickoff <= now or leg.match.status != "scheduled"
               for mb in rows for leg in mb.legs.all())


def get_multibets(day, tab):
    """Saved multibets for (day, tab) as rows.

    Today: the snapshot is refreshed while none of its games has started
    (so late fixture/probability updates are picked up) and frozen from the
    first kickoff on. Past days: whatever was saved; if nothing was, they are
    rebuilt once from that day's pre-match data and marked reconstructed.
    """
    market = TAB_MARKET[tab]
    today = timezone.localdate()
    rows = _load(day, tab)

    if day > today:
        return []

    if day < today:
        if not rows and (today - day).days <= HISTORY_DAYS:
            built = build_multibets(market, day=day, upcoming_only=False, tab=tab)
            if built:
                _save(day, tab, built, "reconstructed")
                rows = _load(day, tab)
        return rows

    # today
    if _started(rows):
        return rows
    built = build_multibets(market, day=day, upcoming_only=True, tab=tab)
    if rows and _signature(built) == _saved_signature(rows):
        return rows
    if built or rows:
        _save(day, tab, built, "live")
        rows = _load(day, tab)
    return rows


def risk_profile(probability, n_legs):
    """Plain-language risk from the model's COMBINED probability. The
    probability multiplies the legs as if independent, so it flatters
    multibets; the labels are deliberately blunt. `one_in` is how often the
    slip is expected to land ("about 1 in 4")."""
    p = float(probability or 0)
    one_in = max(2, round(100.0 / p)) if p > 0 else None
    # "1 in 2" would misread an 87% slip, so likely slips are phrased as N in 10.
    if p <= 0:
        expected = None
    elif p >= 67:
        expected = f"about {min(9, max(7, round(p / 10)))} in 10"
    else:
        expected = f"about 1 in {one_in}"
    if p >= 50:
        label, css = "Moderate risk", "medium"
    elif p >= 30:
        label, css = "High risk", "high"
    else:
        label, css = "Very high risk", "very-high"
    return {"label": label, "css": css, "one_in": one_in, "expected": expected, "many_legs": n_legs >= 8}


def price_info(legs, combined_probability):
    """Fair price, the price worth playing at, and what the bookmakers are
    likely to pay. Odds-free by default: the fair price is 100 / p.

    `estimated` multiplies the bookmaker price where one is known and the
    model price elsewhere. When it is already below the worth-playing price,
    `reachable` is False: telling people to "play at 1.59+" when the known
    legs alone price the slip at 1.30 is advice nobody can follow.
    An edge is only claimed when every leg has a credible bookmaker price."""
    p = float(combined_probability or 0)
    fair = round(100.0 / p, 2) if p > 0 else None
    worth = round(fair * WORTH_PLAYING_MARGIN, 2) if fair else None
    credible = all(
        is_credible_price(leg.get("probability"), leg["odds"])
        for leg in legs if leg["odds_source"] == "market"
    )
    all_market = bool(legs) and all(leg["odds_source"] == "market" for leg in legs) and credible
    any_market = any(leg["odds_source"] == "market" for leg in legs)
    estimated = None
    if legs and any_market and credible:
        estimated = 1.0
        for leg in legs:
            estimated *= float(leg["odds"])
        estimated = round(estimated, 2)
    info = {"fair_odds": fair, "worth_odds": worth,
            "basis": "market" if all_market else "fair", "edge": None, "headline": fair,
            "estimated_odds": estimated,
            "reachable": not (estimated and worth and estimated < worth)}
    if all_market and p > 0:
        info["edge"] = round((p / 100.0) * estimated * 100.0 - 100.0, 1)
        info["headline"] = estimated
    return info


def weakest_leg(legs):
    """The leg with the lowest model probability: the one most likely to sink the slip."""
    return min(legs, key=lambda l: l["probability"]) if legs else None


def present(rows):
    """Turn saved rows into plain dicts with graded legs for the template."""
    out = []
    for mb in rows:
        legs = []
        for leg in mb.legs.all():
            state = settle_leg(leg)
            m = leg.match
            legs.append({
                "id": leg.id,
                "match": m,
                "match_id": leg.match_id,
                "market_type": leg.market_type,
                "label": leg.label,
                "probability": leg.probability,
                "odds": leg.odds,
                "odds_source": leg.odds_source,
                # Model probability minus what the market price implies;
                # only meaningful for real market prices.
                "edge": round(leg.probability - 100.0 / float(leg.odds), 1)
                        if leg.odds_source == "market" and float(leg.odds) > 1
                        and is_credible_price(leg.probability, leg.odds) else None,
                "state": state,
                "score": f"{m.home_score}–{m.away_score}"
                         if m.status == "finished" and m.home_score is not None else "",
            })
        status = settle_multibet([leg["state"] for leg in legs])
        out.append({
            "number": mb.number,
            "legs": legs,
            "combined_odds": mb.combined_odds,
            "combined_probability": mb.combined_probability,
            "status": status,
            "source": mb.source,
            "risk": risk_profile(mb.combined_probability, len(legs)),
            "price": price_info(legs, mb.combined_probability),
            "weakest": weakest_leg(legs),
        })
    return out


def summarise(presented):
    counts = {"won": 0, "lost": 0, "pending": 0, "unverified": 0, "void": 0}
    for mb in presented:
        counts[mb["status"]] += 1
    settled = counts["won"] + counts["lost"]
    counts["total"] = len(presented)
    counts["settled"] = settled
    counts["win_rate"] = round(100 * counts["won"] / settled) if settled else None
    return counts


def day_options(today=None, days=7):
    """Date selector entries, newest first: Today, Yesterday, then dates."""
    today = today or timezone.localdate()
    out = []
    for i in range(days):
        d = today - timedelta(days=i)
        label = "Today" if i == 0 else "Yesterday" if i == 1 else d.strftime("%a %d %b")
        out.append({"day": d, "label": label, "is_today": i == 0})
    return out


def record_for_days(days=HISTORY_DAYS):
    """Won / lost tallies per tab over the last `days` finished days
    (today excluded) from saved multibets only -- nothing is rebuilt here."""
    today = timezone.localdate()
    since = today - timedelta(days=days)
    rows = list(
        Multibet.objects.filter(day__gte=since, day__lt=today).prefetch_related(
            "legs", "legs__match", "legs__match__home_team", "legs__match__away_team",
        )
    )
    stats = {slug: {"won": 0, "lost": 0, "other": 0} for slug, _l, _m in TABS + LEGACY_TABS}
    for mb in rows:
        status = settle_multibet([settle_leg(leg) for leg in mb.legs.all()])
        bucket = stats.get(mb.tab)
        if bucket is None:
            continue
        bucket[status if status in ("won", "lost") else "other"] += 1
    result = []
    for slug, label, _m in TABS + LEGACY_TABS:
        s = stats[slug]
        settled = s["won"] + s["lost"]
        if settled or s["other"]:
            result.append({
                "slug": slug, "label": label, "won": s["won"], "lost": s["lost"],
                "settled": settled,
                "win_rate": round(100 * s["won"] / settled) if settled else None,
            })
    return result


def public_record(days=RECORD_DAYS):
    """Every settled slip of the current tabs over the last `days` days, newest
    first, with the profit at 1 unit each. Only slips saved before kick-off
    count; ones rebuilt afterwards for the admin history never do."""
    slugs = [slug for slug, _l, _m in TABS]
    saved = (Multibet.objects
             .filter(source="live", tab__in=slugs, day__gte=timezone.localdate() - timedelta(days=days))
             .order_by("-day", "tab", "number")
             .prefetch_related("legs__match__home_team", "legs__match__away_team"))
    rows = []
    for mb in saved:
        legs = [(settle_leg(leg), leg.odds) for leg in mb.legs.all()]
        profit = slip_profit(legs)
        if profit is None:
            continue
        rows.append({"day": mb.day, "label": TAB_LABEL[mb.tab], "odds": mb.combined_odds,
                     "status": settle_multibet([state for state, _odds in legs]), "profit": profit})
    return {"rows": rows, "days": days,
            "won": sum(1 for r in rows if r["status"] == "won"),
            "lost": sum(1 for r in rows if r["status"] == "lost"),
            "profit": round(sum(r["profit"] for r in rows), 2)}


def parse_day(value):
    """?date=YYYY-MM-DD -> a date inside the browsable window, else today."""
    today = timezone.localdate()
    try:
        day = datetime.strptime(value or "", "%Y-%m-%d").date()
    except ValueError:
        return today
    if day > today or (today - day).days > HISTORY_DAYS:
        return today
    return day


def tab_odds_window(tab):
    """(min, max) combined odds a LEGACY tab aimed for; tiers have no odds target."""
    if tab == "mega":
        return MEGA["min_odds"], MEGA["max_odds"]
    if tab in BIG_TIERS or tab in SMALL_TIERS:
        return (BIG_TIERS.get(tab) or SMALL_TIERS[tab])["window"]
    if tab in TIERS:
        return None, None
    from .multibets import MIN_ODDS, MAX_ODDS
    return MIN_ODDS, MAX_ODDS


def tab_min_confidence(tab):
    if tab in BIG_TIERS or tab in SMALL_TIERS:
        return (BIG_TIERS.get(tab) or SMALL_TIERS[tab])["min_prob"]
    if tab in TIERS:
        return TIERS[tab]["min_prob"]
    return MEGA["min_confidence"] if tab == "mega" else ACCA_MIN_CONFIDENCE
