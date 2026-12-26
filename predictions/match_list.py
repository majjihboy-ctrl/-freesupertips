"""The match list: one tip per match, grouped by league, with a button for
every kind of bet. Everything else about a match is one tap away on its page.
"""
from datetime import date

from . import bigger_odds, money, pick_engine
from .league_order import league_sort_key
from .market_data import price_for_pick
from .market_picks import is_credible_price

# key -> (button, selections, chance from which a match belongs on the list)
MARKETS = {
    "match_result": ("Straight win", ("1x2:home", "1x2:away"), 50),
    "over_15": ("Over 1.5", ("ou:over_1.5",), 70),
    "over_25": ("Over 2.5", ("ou:over_2.5",), 55),
    "under_25": ("Under 2.5", ("ou:under_2.5",), 60),
    "under_35": ("Under 3.5", ("ou:under_3.5",), 72),
    "btts": ("Both teams score", ("btts:yes",), 55),
    "draw": ("Draw", ("1x2:draw",), 30),
    "draw_no_bet": ("Draw no bet", ("dnb:home", "dnb:away"), 62),
    "double_chance": ("Double chance", ("dc:home_draw", "dc:away_draw", "dc:home_away"), 72),
}
_MAIN_ORDER = ("low", "medium", "high")
# Days before this one were shown medium first. They keep that order: showing
# another tip now would rewrite which of them won.
LOW_FIRST_FROM = date(2026, 12, 27)
_OLD_ORDER = ("medium", "low", "high")


def main_tip(tips, day):
    """The one tip a match shows in the list: the safest. Chosen by risk level, which is
    fixed for the day, so the tip does not change when prices move."""
    order = _MAIN_ORDER if day >= LOW_FIRST_FROM else _OLD_ORDER
    return min(tips, key=lambda t: order.index(t["level"])) if tips else None


def _market_tip(fixture, classes, stats):
    """The likelier of `classes` for this match, as a tip row, or None."""
    match, prediction = fixture["match"], fixture["top_tip"]
    home, away = match.home_team.name, match.away_team.name
    shown = {}
    for prefix in ("", "alt_", "big_"):
        label = getattr(prediction, f"{prefix}label") if prefix else prediction.prediction
        if label:
            cls = pick_engine.selection_class(getattr(prediction, f"{prefix}market_type"), label, home, away)
            shown[cls] = getattr(prediction, f"{prefix}confidence")
    best = None
    for market_type, label, _raw, prob, cls in pick_engine.calibrated_selections(
            prediction.markets, home, away, stats, match.league_id):
        if cls not in classes:
            continue
        chance = int(float(shown.get(cls) or prob) + 0.5)      # same chance as on the match page
        if best is None or chance > best["conf"]:
            best = {"label": label, "market_type": market_type, "conf": chance, "cls": cls}
    if best is None:
        return None
    price = price_for_pick(match.market_odds, best["market_type"], best["label"], home, away)
    best["real"] = bool(price and is_credible_price(best["conf"], price))
    best["odds"] = round(price if best["real"] else 100.0 / best["conf"], 2)
    best["level"] = bigger_odds.level_for(best["conf"])
    best["hit"] = grade(match, best["market_type"], best["label"]) if fixture["state"] == "finished" else None
    return best


def grade(match, market_type, label):
    if match.home_score is None or match.away_score is None:
        return None
    cls = pick_engine.selection_class(market_type, label, match.home_team.name, match.away_team.name)
    return pick_engine.grade_class(cls, match.home_score, match.away_score)


def for_market(fixtures, key):
    """(fixture, tip) for every match likely enough for the market; [] when none is."""
    _button, classes, floor = MARKETS[key]
    stats = pick_engine.load_stats()
    found = [(f, tip) for f in fixtures if (tip := _market_tip(f, classes, stats))]
    return [(f, t) for f, t in found if t["conf"] >= floor and t["odds"] >= money.MIN_SHOWN_ODDS]


def row(match, state, tip=None, home_code="", away_code="", prices=None):
    return {"match": match, "state": state, "tip": tip, "home_code": home_code, "away_code": away_code,
            "prices": prices}


def by_league(rows):
    """[{"league", "rows"}]: leagues with games to come first, then by how
    well known they are; games by kick-off inside each."""
    groups = {}
    for r in rows:
        groups.setdefault(r["match"].league_id, {"league": r["match"].league, "rows": []})["rows"].append(r)
    for g in groups.values():
        g["rows"].sort(key=lambda r: (r["match"].kickoff, r["match"].pk))
    return sorted(groups.values(), key=lambda g: (all(r["state"] == "finished" for r in g["rows"]),
                                                  league_sort_key(g["league"])))
