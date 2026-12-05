"""Tiered multibets: probability that still pays something.

A slip of near-certainties is worthless. Two 93% double chances multiply to a
model price of 1.14: after the bookmaker's margin you would be staking 100 to
win about 10, and one upset loses everything. So each tier asks for BOTH a
sensible chance per leg AND a minimum return, measured on the model's own fair
price (100 / probability), never on bookmaker odds:

    banker     2 legs     combined model price  1.50 - 2.30    legs >= 72%
    standard   3-4 legs                         2.30 - 4.50    legs >= 68%
    long shot  4-5 legs                         4.50 - 9.00    legs >= 65%

Within a tier the legs are chosen for INFORMATION, not safety: how far the
calibrated probability sits above that selection's everyday hit rate (see
pick_engine.info_bits). A 90% Over 1.5 says little; a 78% win for a clear
favourite says more. Double chance is never used: it covers two of three
outcomes, so it adds probability and almost no return. Nothing is forced: when
no combination meets a tier's window, that tier shows fewer slips or none.

One leg per match per slip, at most two legs per league per slip, and a match is
used once per tier so slips are independent of each other.

Pure Python. `options` are dicts:
    {"match_id", "market_type", "label", "probability" (0-100, calibrated),
     optional "bits", "league_id", "kickoff", "odds" + "odds_source"}
Every returned leg gets "odds" (market price, else the fair price 100/p) and
"odds_source". Combined probability multiplies the legs as if independent,
which flatters correlated legs.
"""
from itertools import combinations

LEAGUE_CAP = 2
WORTH_PLAYING_MARGIN = 1.05      # play only if your bookmaker pays 5% over fair
EXCLUDED_MARKETS = {"double_chance"}
PER_MATCH_OPTIONS = 2            # best two selections per match go into the search
# Legs considered per slip size: the search is C(pool, size), so larger slips search fewer legs.
SEARCH_POOL = {2: 60, 3: 36, 4: 26, 5: 22}

TIERS = {
    "banker":   {"label": "Banker",    "sizes": [2, 2, 2], "min_prob": 72.0, "window": (1.50, 2.30),
                 "blurb": "2 legs, each 72%+ model probability, model price about 1.5 to 2.3"},
    "standard": {"label": "Standard",  "sizes": [3, 4, 3], "min_prob": 68.0, "window": (2.30, 4.50),
                 "blurb": "3-4 legs, each 68%+, model price about 2.3 to 4.5"},
    "longshot": {"label": "Long shot", "sizes": [5, 4],    "min_prob": 65.0, "window": (4.50, 9.00),
                 "blurb": "4-5 legs, each 65%+, model price about 4.5 to 9. Most slips like this lose"},
}


def _priced(option):
    row = dict(option)
    p = float(row["probability"])
    supplied = row.get("odds")
    if supplied and float(supplied) > 1.0:
        row["odds"] = float(supplied)
        row["odds_source"] = row.get("odds_source", "market")
    else:
        row["odds"] = 100.0 / p
        row["odds_source"] = "model"
    row["bits"] = float(row.get("bits") or 0.0)
    return row


def _candidates(options, min_prob):
    """Up to PER_MATCH_OPTIONS best selections per match (information first,
    then probability), double chance excluded, ranked best first."""
    by_match = {}
    for o in options:
        if o.get("market_type") in EXCLUDED_MARKETS or float(o["probability"]) < min_prob:
            continue
        by_match.setdefault(o["match_id"], []).append(_priced(o))
    pool = []
    for rows in by_match.values():
        rows.sort(key=lambda r: (-r["bits"], -r["probability"]))
        pool.extend(rows[:PER_MATCH_OPTIONS])
    pool.sort(key=lambda r: (-r["bits"], -r["probability"], r["match_id"]))
    return pool


def _valid(combo, lo, hi):
    if len({o["match_id"] for o in combo}) != len(combo):
        return None
    per_league = {}
    for o in combo:
        lg = o.get("league_id")
        if lg is not None:
            per_league[lg] = per_league.get(lg, 0) + 1
            if per_league[lg] > LEAGUE_CAP:
                return None
    prob = 1.0
    for o in combo:
        prob *= o["probability"] / 100.0
    fair = 1.0 / prob
    return (prob, fair) if lo <= fair <= hi else None


def _pool_for(pool, size, lo, hi):
    """Candidates for one slip size, best first. Information leads; ties (and the
    no-history case, where every leg has 0 bits) are broken by closeness to the
    per-leg probability that would land mid-window, so the pool holds legs that
    can actually reach the tier's return instead of only the safest ones."""
    mid = (lo * hi) ** 0.5
    target = 100.0 * (1.0 / mid) ** (1.0 / size)
    ranked = sorted(pool, key=lambda o: (-round(o["bits"], 2), abs(o["probability"] - target), o["match_id"]))
    return ranked[:SEARCH_POOL.get(size, 20)]


def assemble_tier(options, tier):
    spec = TIERS[tier]
    lo, hi = spec["window"]
    pool = _candidates(options, spec["min_prob"])
    slips = []
    for size in spec["sizes"]:
        best = None
        for combo in combinations(_pool_for(pool, size, lo, hi), size):
            ok = _valid(combo, lo, hi)
            if not ok:
                continue
            prob, _fair = ok
            key = (round(sum(o["bits"] for o in combo), 4), prob)
            if best is None or key > best[0]:
                best = (key, combo, prob)
        if best is None:
            break                      # never force a slip outside the window
        _key, combo, prob = best
        used = {o["match_id"] for o in combo}
        pool = [o for o in pool if o["match_id"] not in used]

        odds = 1.0
        legs = []
        for o in combo:
            odds *= o["odds"]
            leg = dict(o)
            leg["odds"] = round(o["odds"], 2)
            legs.append(leg)
        legs.sort(key=lambda l: (l.get("kickoff") is None, l.get("kickoff") or 0, l["match_id"]))
        slips.append({
            "number": len(slips) + 1,
            "legs": legs,
            "combined_odds": round(odds, 2),
            "combined_probability": round(prob * 100, 1),
        })
    return slips
