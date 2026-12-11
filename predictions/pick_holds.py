"""Which tips to hold back ("no tip") before kickoff.

Bzzoiro's forecast already leans on the bookmaker consensus price and is
recalculated every two hours, while prices are re-read every 15 minutes.
So the useful checks are the ones that catch what the forecast hasn't seen
yet, or a price that can't be trusted:

  low       calibrated chance below the floor (pick_engine.MIN_PROB)
  thin      fewer than MIN_BOOKS bookmakers price the selection: the
            consensus -- and the forecast anchored to it -- is shaky
  drift     the price has drifted DRIFT_PCT or more since the tip was set
            (the market is backing away from it: team news, lineups)
  disagree  the model's chance is DISAGREE_PTS points above the market's
            margin-free chance (the forecast is stale or the market knows more)

A held tip is hidden everywhere and not counted in the record. The decision
is re-made on every odds sweep up to kickoff (a recovered price brings the
tip back) and frozen from kickoff on, so nothing is decided with hindsight.
Set TIP_HOLDS=False to switch the whole thing off.
"""
from django.conf import settings
from django.utils import timezone

from . import market_data as md
from . import pick_engine as pe
from .models import Prediction

MIN_BOOKS = 5
DRIFT_PCT = 8.0
DISAGREE_PTS = 12.0


def _raw_probability(p):
    home, away = p.match.home_team.name, p.match.away_team.name
    for mt, label, prob in pe.pick_selections(p.markets or {}, home, away):
        if mt == p.market_type and label == p.prediction:
            return prob
    return None


def hold_reasons(p):
    """List of reasons to hold this tip back (empty = publish)."""
    reasons = []
    if p.confidence is not None and p.confidence < pe.MIN_PROB:
        reasons.append("low")
    blob = p.match.market_odds or {}
    home, away = p.match.home_team.name, p.match.away_team.name
    key = md.pick_odds_key(p.market_type, p.prediction, home, away)
    if key and blob:
        books = (blob.get("books") or {}).get(key)
        if books is None and key.startswith(("dc_", "dnb_")):
            books = (blob.get("books") or {}).get("home_win")
        if books is not None and books < MIN_BOOKS:
            reasons.append("thin")
        now_price = md.price_for_pick(blob, p.market_type, p.prediction, home, away)
        if p.pick_price and now_price and p.pick_price_label == p.prediction:
            if (now_price / float(p.pick_price) - 1.0) * 100.0 >= DRIFT_PCT:
                reasons.append("drift")
        market = md.fair_probability(blob, key)
        raw = _raw_probability(p)
        if market is not None and raw is not None and raw - market >= DISAGREE_PTS:
            reasons.append("disagree")
    return reasons


def evaluate_holds(match_ids=None):
    """Re-decide every upcoming tip. Returns (held, published) counts."""
    enabled = getattr(settings, "TIP_HOLDS", True)
    qs = (Prediction.all_objects
          .filter(source="bzzoiro", match__kickoff__gt=timezone.now())
          .select_related("match__home_team", "match__away_team"))
    if match_ids is not None:
        qs = qs.filter(match_id__in=list(match_ids))
    changed, held, published = [], 0, 0
    for p in qs:
        reasons = hold_reasons(p) if enabled else []
        withheld, reason = bool(reasons), ",".join(reasons)
        held += withheld
        published += not withheld
        if (p.withheld, p.withheld_reason) != (withheld, reason):
            p.withheld, p.withheld_reason = withheld, reason
            changed.append(p)
    if changed:
        Prediction.all_objects.bulk_update(changed, ["withheld", "withheld_reason"])
        _clear_page_caches()
    return held, published


def _clear_page_caches():
    """Tip lists are cached for two minutes; drop them so a held or released
    tip shows up straight away."""
    from django.core.cache import cache
    try:
        cache.delete_pattern("*predictions_list_*")  # django-redis
    except AttributeError:
        pass
