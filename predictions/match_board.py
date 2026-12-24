"""Chances shown on the match page, in the same numbers as the tips.

The supplier's raw percentages are calibrated before a tip is published, so
printing them raw next to the tip shows two different chances for one bet.
Here every selection is calibrated the same way, then fitted to the published
tips: a tip's own row always shows the tip's chance, and home, draw and away
still add up to 100.
"""
from . import pick_engine as pe

_SIDES = ("home", "draw", "away")
_RESULT_SETS = {
    "1x2:home": ({"home"}, set(_SIDES)), "1x2:draw": ({"draw"}, set(_SIDES)), "1x2:away": ({"away"}, set(_SIDES)),
    "dc:home_draw": ({"home", "draw"}, set(_SIDES)), "dc:away_draw": ({"away", "draw"}, set(_SIDES)),
    "dc:home_away": ({"home", "away"}, set(_SIDES)),
    "dnb:home": ({"home"}, {"home", "away"}), "dnb:away": ({"away"}, {"home", "away"}),
}


def _fit_result(result, published):
    """Scale home/draw/away until every published result tip has its chance
    (iterative proportional fitting; tips on one card never contradict)."""
    rules = [(*_RESULT_SETS[c], p / 100.0) for c, p in published.items() if c in _RESULT_SETS]
    for _ in range(60):
        for win, universe, target in rules:
            total = sum(result[s] for s in universe)
            inside = sum(result[s] for s in win)
            if not 0 < inside < total:
                continue
            up, down = target * total / inside, (1 - target) * total / (total - inside)
            for s in universe:
                result[s] *= up if s in win else down
        total = sum(result.values())
        for s in result:
            result[s] *= 100.0 / total
    return result


def _whole(values):
    """Round to whole percentages that still add up to 100."""
    floors = [int(v) for v in values]
    order = sorted(range(len(values)), key=lambda i: floors[i] - values[i])
    for i in order[:100 - sum(floors)]:
        floors[i] += 1
    return floors


def build(markets, home, away, tips, stats=None, league=None):
    """{"result": [home, draw, away rows], "groups": [{"group", "rows"}]}.
    `tips` are the published tips: dicts with market_type, label and conf."""
    chance = {cls: prob for _mt, _label, _raw, prob, cls
              in pe.calibrated_selections(markets, home, away, stats, league)}
    published = {}
    for tip in tips:
        cls = pe.selection_class(tip["market_type"], tip["label"], home, away)
        if cls and tip["conf"]:
            published[cls] = float(tip["conf"])

    out = {"result": [], "groups": []}
    if all(f"1x2:{s}" in chance for s in _SIDES):
        fitted = _fit_result({s: chance[f"1x2:{s}"] for s in _SIDES}, published)
        pcts = _whole([fitted[s] for s in _SIDES])
        best = max(pcts)
        names = {"home": home, "draw": "Draw", "away": away}
        out["result"] = [{"side": s, "label": names[s], "pct": p, "best": p == best} for s, p in zip(_SIDES, pcts)]

    def pair(yes, no):
        """Whole-number chance of `yes`; the two sides add up to 100."""
        if yes in published:
            return int(published[yes])
        if no in published:
            return 100 - int(published[no])
        if yes not in chance or no not in chance:
            return None
        return int(100.0 * chance[yes] / (chance[yes] + chance[no]) + 0.5)

    goals, fixed = [], []
    for line in ("1.5", "2.5", "3.5"):
        over = pair(f"ou:over_{line}", f"ou:under_{line}")
        if over is not None:
            goals.append([line, over])
            fixed.append(f"ou:over_{line}" in published or f"ou:under_{line}" in published)
    # A higher line can never be likelier than a lower one; the tip's row wins.
    for i, (_line, over) in enumerate(goals):
        if not fixed[i]:
            above = [g[1] for g, f in zip(goals[:i], fixed[:i]) if f]
            below = [g[1] for g, f in zip(goals[i + 1:], fixed[i + 1:]) if f]
            over = min([over] + above)
            goals[i][1] = max([over] + below)
    for i in range(1, len(goals)):
        if goals[i][1] > goals[i - 1][1] and not fixed[i]:
            goals[i][1] = goals[i - 1][1]
    if goals:
        out["groups"].append({"group": "Goals", "rows": [
            {"left": f"Over {line}", "right": f"Under {line}", "left_pct": o, "right_pct": 100 - o} for line, o in goals]})
    yes = pair("btts:yes", "btts:no")
    if yes is not None:
        out["groups"].append({"group": "Both teams to score", "rows": [
            {"left": "Yes", "right": "No", "left_pct": yes, "right_pct": 100 - yes}]})
    corners = (markets or {}).get("corners") or {}
    rows = []
    for key, line in (("prob_over_85", "8.5"), ("prob_over_95", "9.5"), ("prob_over_105", "10.5")):
        try:
            over = int(float(corners[key]) + 0.5)
        except (KeyError, TypeError, ValueError):
            continue
        rows.append({"left": f"Over {line}", "right": f"Under {line}", "left_pct": over, "right_pct": 100 - over})
    if rows:
        out["groups"].append({"group": "Corners", "rows": rows})
    return out
