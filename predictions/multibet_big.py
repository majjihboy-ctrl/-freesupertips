"""Multibets that pay: combined odds of 10 or more.

Each slip joins one selection from each of several matches. The legs are the
same kind of bet as a money pick (see money.py): mid prices with a chance not
far above the bookmaker's own, chosen so that chance x odds of the whole slip
is as high as possible inside the tab's odds window. Real bookmaker prices are
used first; if they cannot reach the window, longer legs are allowed, and
last of all the model's own prices for every leg.

A slip at 10+ odds wins at most about one time in ten, whatever the legs look
like. Pure Python; `options` are the dicts multibet_service builds.
"""
from itertools import combinations
from math import prod

TIERS = {
    "ten":    {"label": "10+ odds", "window": (10.0, 20.0), "count": 3, "min_prob": 0,
               "blurb": "Combined odds 10 to 20"},
    "twenty": {"label": "20+ odds", "window": (20.0, 50.0), "count": 3, "min_prob": 0,
               "blurb": "Combined odds 20 to 50"},
    "fifty":  {"label": "50+ odds", "window": (50.0, 150.0), "count": 2, "min_prob": 0,
               "blurb": "Combined odds 50 to 150"},
}
SIZES = (2, 3, 4, 5, 6)
LEG_ODDS = (1.50, 3.50)
LEG_ODDS_WIDE = (1.30, 6.00)
MAX_GAP = 12.0      # points a leg's chance may sit above the bookmaker's implied chance
POOL = 14           # legs searched per slip: C(14, 6) is about 3,000


def _pool(options, real, leg_odds):
    """The best selection of each match, best return first."""
    best = {}
    for o in options:
        chance = float(o["probability"])
        if real:
            if o.get("odds_source") != "market" or chance - 100.0 / float(o["odds"]) > MAX_GAP:
                continue
            odds = round(float(o["odds"]), 2)
        else:
            odds = 100.0 / chance      # exact: the page prices such a slip at 100 / its chance
        if not leg_odds[0] <= odds <= leg_odds[1]:
            continue
        row = dict(o, odds=odds, odds_source="market" if real else "model", value=chance / 100.0 * odds)
        # Equal value (always so for model prices): the longer price gets to 10 with fewer legs.
        key = (round(row["value"], 3), odds)
        if o["match_id"] not in best or key > best[o["match_id"]][0]:
            best[o["match_id"]] = (key, row)
    return [row for _key, row in sorted(best.values(), key=lambda kr: (-kr[0][0], -kr[0][1], kr[1]["match_id"]))]


def _best_slip(pool, lo, hi):
    best = None
    for size in SIZES:
        for combo in combinations(pool[:POOL], size):
            odds = prod(o["odds"] for o in combo)
            # a hair above the floor, so rounding never shows 9.99
            if not lo * 1.005 <= odds <= hi:
                continue
            chance = prod(o["probability"] / 100.0 for o in combo)
            key = (round(chance * odds, 3), chance)
            if best is None or key > best[0]:
                best = (key, combo, odds, chance)
    return best


def assemble(options, tab):
    spec = TIERS[tab]
    lo, hi = spec["window"]
    slips = []
    for real, leg_odds in ((True, LEG_ODDS), (True, LEG_ODDS_WIDE), (False, LEG_ODDS), (False, LEG_ODDS_WIDE)):
        pool = _pool(options, real, leg_odds)
        while len(slips) < spec["count"]:
            found = _best_slip(pool, lo, hi)
            if not found:
                break
            _key, combo, odds, chance = found
            used = {o["match_id"] for o in combo}
            pool = [o for o in pool if o["match_id"] not in used]      # each match once per tab
            legs = sorted(combo, key=lambda l: (l.get("kickoff") is None, l.get("kickoff") or 0, l["match_id"]))
            slips.append({"number": len(slips) + 1, "legs": legs, "combined_odds": round(odds, 2),
                          "combined_probability": round(chance * 100, 2)})
        if slips:
            break
    return slips
