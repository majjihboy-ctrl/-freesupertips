"""Small multibets: two or three likely legs, up to six slips per tab a day.

Every extra leg gives the bookmaker another cut and multiplies any mistake in
the model, so slips are short and built only from legs the model and the
bookmakers agree on:

  * a real bookmaker price from 1.25 to 1.60 (never a model price)
  * a calibrated chance of at least 65%
  * at most MAX_GAP points between that chance and the one the price implies,
    in either direction
  * bets that win or lose outright: no double chance, no draw no bet

Among the slips inside the odds window the MOST LIKELY one is chosen, not the
one with the best chance x odds: that rule mostly found the matches where the
model was too confident. One leg per match, one per league. The next slip is
built the same way from the matches still unused, so slip 1 is the likeliest and
one bad result sinks one slip per tab. When nothing fits there are fewer slips,
or none; the rules are never relaxed to reach COUNT.

Pure Python; `options` are the dicts multibet_service builds.
"""
from itertools import combinations
from math import prod

TIERS = {
    "double": {"label": "2 matches", "legs": 2, "window": (1.80, 2.50), "min_prob": 65.0},
    "treble": {"label": "3 matches", "legs": 3, "window": (2.50, 4.00), "min_prob": 65.0},
}
COUNT = 6           # slips per tab: an upper bound, never a target
LEG_ODDS = (1.25, 1.60)
MAX_GAP = 4.0
EXCLUDED_MARKETS = {"double_chance", "draw_no_bet"}
# The likeliest legs are the shortest priced, and three of those cannot reach
# the window, so the search keeps the likeliest few of each price band.
BANDS = (1.35, 1.45, LEG_ODDS[1])
PER_BAND = 14


def _pool(options, min_prob):
    bands = [[] for _ in BANDS]
    for o in options:
        if o.get("odds_source") != "market" or o["market_type"] in EXCLUDED_MARKETS:
            continue
        odds, chance = round(float(o["odds"]), 2), float(o["probability"])
        if not LEG_ODDS[0] <= odds <= LEG_ODDS[1] or chance < min_prob:
            continue
        if abs(chance - 100.0 / odds) > MAX_GAP:
            continue
        band = next(i for i, top in enumerate(BANDS) if odds <= top)
        bands[band].append(dict(o, odds=odds))
    pool = []
    for rows in bands:
        rows.sort(key=lambda o: (-o["probability"], -o["odds"], o["match_id"], o["label"]))
        pool.extend(rows[:PER_BAND])
    return pool


def assemble(options, tab):
    """Up to COUNT slips, likeliest first, no match used twice."""
    slips = []
    while len(slips) < COUNT:
        slip = _best_slip(options, tab)
        if slip is None:
            break
        slips.append(dict(slip, number=len(slips) + 1))
        used = {leg["match_id"] for leg in slip["legs"]}
        options = [o for o in options if o["match_id"] not in used]
    return slips


def _best_slip(options, tab):
    spec = TIERS[tab]
    lo, hi = spec["window"]
    best = None
    for combo in combinations(_pool(options, spec["min_prob"]), spec["legs"]):
        odds = round(prod(o["odds"] for o in combo), 2)
        if not lo <= odds <= hi:
            continue
        if len({o["match_id"] for o in combo}) < len(combo) or len({o["league_id"] for o in combo}) < len(combo):
            continue
        chance = prod(o["probability"] / 100.0 for o in combo)
        key = (round(chance, 6), odds)
        if best is None or key > best[0]:
            best = (key, combo, odds, chance)
    if best is None:
        return None
    _key, combo, odds, chance = best
    legs = sorted(combo, key=lambda o: (o.get("kickoff") is None, o.get("kickoff") or 0, o["match_id"]))
    return {"legs": legs, "combined_odds": odds, "combined_probability": round(chance * 100, 1)}
