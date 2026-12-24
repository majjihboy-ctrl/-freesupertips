"""Risk levels on a match card: low, medium and high.

The main tip sits in whichever level its chance falls in. Two more can be
added beside it: the other of low / medium ("alt") and a high-risk one paying
2.00 or more ("big"). A real bookmaker price is used when one is quoted,
otherwise the model's fair price (100 / probability), shown with "~". The
choices are stored on the Prediction and frozen with the main tip on match day.
Tips on one card never contradict each other: some scoreline wins them all.
"""
from decimal import Decimal

from . import pick_engine
from .market_data import price_for_pick
from .market_picks import is_credible_price

LOW_MIN = 70        # chance (%) at or above which a tip is low risk
MEDIUM_MIN = 50     # ... medium risk; anything under is high risk
LOW_MAX = 92        # near-certainties pay too little to be a tip
TARGET_ODDS = 2.00
MAX_ODDS = 3.50     # beyond this the chance is too small to call a tip
LEVELS = [("low", "Low risk"), ("medium", "Medium risk"), ("high", "High risk")]
ALT_FIELDS = ["alt_label", "alt_market_type", "alt_confidence", "alt_odds", "alt_real"]
BIG_FIELDS = ["big_label", "big_market_type", "big_confidence", "big_odds", "big_real"]
FIELDS = ALT_FIELDS + BIG_FIELDS

_SCORES = [(h, a) for h in range(8) for a in range(8)]


def level_for(chance):
    chance = chance or 0
    if chance >= LOW_MIN:
        return "low"
    return "medium" if chance >= MEDIUM_MIN else "high"


def compatible(classes):
    """True when at least one final score wins every selection."""
    classes = [c for c in classes if c]
    return any(all(pick_engine.grade_class(c, h, a) is True for c in classes) for h, a in _SCORES)


def _candidates(markets, home, away, market_odds, stats, league, taken):
    for market_type, label, raw in pick_engine.pick_selections(markets, home, away):
        if market_type not in pick_engine.GRADABLE_MARKETS or raw is None:
            continue
        cls = pick_engine.selection_class(market_type, label, home, away)
        if cls is None or cls in taken or pick_engine.xg_conflict(cls, markets):
            continue
        if not compatible(taken + [cls]):
            continue
        prob = pick_engine.calibrated(raw, cls, stats, league)
        price = price_for_pick(market_odds, market_type, label, home, away)
        if price and not is_credible_price(prob, price):
            continue
        # A quoted price is never replaced by the model's.
        odds = price or round(100.0 / prob, 2)
        base = pick_engine.everyday_rate(cls, stats)
        bits = pick_engine.info_bits(prob, base) if base is not None else 0.0
        yield {"cls": cls, "market_type": market_type, "label": label, "prob": prob,
               "chance": int(prob + 0.5), "bits": bits, "real": bool(price),
               "odds": Decimal(str(round(odds, 2)))}


def choose(level, markets, home, away, market_odds=None, stats=None, league=None, taken=()):
    """The tip for one level as a dict, or None."""
    pool = []
    for c in _candidates(markets, home, away, market_odds, stats, league, list(taken)):
        if level_for(c["chance"]) != level:
            continue
        if level == "low" and c["chance"] > LOW_MAX:
            continue
        if level == "high" and not TARGET_ODDS <= c["odds"] <= MAX_ODDS:
            continue
        pool.append(c)
    if not pool:
        return None
    if level == "high":
        return max(pool, key=lambda c: (c["real"], c["prob"]))
    return max(pool, key=lambda c: (c["bits"], c["prob"]))


def apply(prediction, stats):
    """Set the alt_* and big_* fields from the prediction's markets and the
    match's current prices. Returns True when something changed (caller saves)."""
    match = prediction.match
    home, away = match.home_team.name, match.away_team.name
    main_level = level_for(prediction.confidence)
    main_cls = pick_engine.selection_class(prediction.market_type, prediction.prediction, home, away)
    taken = [main_cls] if main_cls else []
    args = (prediction.markets, home, away, match.market_odds, stats, match.league_id)

    alt = choose("medium" if main_level == "low" else "low", *args, taken=taken)
    if alt:
        taken.append(alt["cls"])
    big = None if main_level == "high" else choose("high", *args, taken=taken)

    changed = False
    for fields, tip in ((ALT_FIELDS, alt), (BIG_FIELDS, big)):
        values = ([tip["label"], tip["market_type"], tip["chance"], tip["odds"], tip["real"]]
                  if tip else ["", "", None, None, False])
        for field, value in zip(fields, values):
            if getattr(prediction, field) != value:
                changed = True
                setattr(prediction, field, value)
    return changed
