"""Tiered multibets: few legs, high calibrated probability, honest price.

Why this replaces the old "combined odds 4-5, up to 20 legs" rule: every leg
carries the bookmaker's margin, and margins multiply. Chasing an odds target
forces many legs, which minimises both the hit chance and the expected return
even for a perfect model. So a slip is built from PROBABILITY, not from a price:

    banker    2 legs, every leg >= 80% calibrated probability
    standard  3-4 legs, every leg >= 72%
    long shot 5 legs, every leg >= 70%

Nothing is forced: if too few legs qualify, a tier shows fewer slips or none.
One leg per match per slip, at most two legs per league per slip (legs in the
same competition move together more than the maths assumes), and a match is
used at most once per tier so slips are independent of each other.

Pure Python. `options` are dicts:
    {"match_id", "market_type", "label", "probability" (0-100, calibrated),
     optional "league_id", "kickoff", "odds" + "odds_source" (a real market price)}
Every returned leg gets "odds" (market price, else the fair price 100/p) and
"odds_source". Combined odds are the product of those; combined probability
multiplies the legs as if independent, which flatters correlated legs.
"""

LEAGUE_CAP = 2
WORTH_PLAYING_MARGIN = 1.05   # play only if your bookmaker pays 5% over fair

TIERS = {
    "banker":   {"label": "Banker",    "sizes": [2, 2, 2], "min_prob": 80.0,
                 "blurb": "2 legs, each 80%+ model probability"},
    "standard": {"label": "Standard",  "sizes": [3, 4, 3], "min_prob": 72.0,
                 "blurb": "3-4 legs, each 72%+ model probability"},
    "longshot": {"label": "Long shot", "sizes": [5, 5],    "min_prob": 70.0,
                 "blurb": "5 legs, each 70%+ model probability. Most slips like this lose"},
}


def _one_per_match(options, min_prob):
    """Best qualifying selection per match (highest probability; a real market
    price breaks a tie)."""
    best = {}
    for o in options:
        p = float(o["probability"])
        if p < min_prob:
            continue
        key = o["match_id"]
        rank = (p, 1 if o.get("odds") else 0)
        if key not in best or rank > best[key][0]:
            best[key] = (rank, o)
    return [o for _rank, o in sorted(best.values(), key=lambda r: (-r[0][0], r[1]["match_id"]))]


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
    return row


def assemble_tier(options, tier):
    spec = TIERS[tier]
    remaining = [_priced(o) for o in _one_per_match(options, spec["min_prob"])]
    slips = []
    for size in spec["sizes"]:
        picked, per_league = [], {}
        for o in remaining:
            lg = o.get("league_id")
            if lg is not None and per_league.get(lg, 0) >= LEAGUE_CAP:
                continue
            picked.append(o)
            if lg is not None:
                per_league[lg] = per_league.get(lg, 0) + 1
            if len(picked) == size:
                break
        if len(picked) < size:
            break                      # never force a slip out of weaker legs
        ids = {o["match_id"] for o in picked}
        remaining = [o for o in remaining if o["match_id"] not in ids]

        odds, prob = 1.0, 1.0
        legs = []
        for o in picked:
            odds *= o["odds"]
            prob *= o["probability"] / 100.0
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
