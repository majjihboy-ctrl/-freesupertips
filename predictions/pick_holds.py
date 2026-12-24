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

A held tip is hidden everywhere and not counted in the record. Before match
day the decision is re-made on every odds sweep. On match day (local time)
the day's list is decided once and then locked, so a visitor who comes back
sees the same matches and picks: nothing is hidden or released after that, the
import no longer rewrites the pick, and a tip that first shows up later the
same day is held as "late". The price checks are off by default (every match gets a tip); set
TIP_HOLDS=True to switch them on.
"""
from datetime import timedelta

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


def is_locked(p, match=None):
    """True once this tip's match-day decision has been made. A match moved to
    another date is decided again on its new day."""
    match = match or p.match
    return bool(p.locked_at) and timezone.localdate(p.locked_at) == timezone.localdate(match.kickoff)


def evaluate_holds():
    """Decide every upcoming tip that is not locked yet. Returns (held,
    published) counts over all upcoming tips."""
    enabled = getattr(settings, "TIP_HOLDS", False)
    now = timezone.now()
    today = timezone.localdate(now)
    qs = list(Prediction.all_objects
              .filter(source="bzzoiro", match__kickoff__gt=now)
              .select_related("match__home_team", "match__away_team"))
    day_start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
    list_is_set = Prediction.all_objects.filter(
        source="bzzoiro", locked_at__gte=day_start,
        match__kickoff__gte=day_start, match__kickoff__lt=day_start + timedelta(days=1),
    ).exists()

    changed, visibility_changed, held, published = [], False, 0, 0
    for p in qs:
        if not is_locked(p):
            match_day = timezone.localdate(p.match.kickoff) == today
            if match_day and list_is_set:
                reasons = ["late"]
            else:
                reasons = hold_reasons(p) if enabled else []
            withheld, reason = bool(reasons), ",".join(reasons)
            differs = (p.withheld, p.withheld_reason) != (withheld, reason)
            if differs or match_day:
                visibility_changed = visibility_changed or p.withheld != withheld
                p.withheld, p.withheld_reason = withheld, reason
                if match_day:
                    p.locked_at = now
                changed.append(p)
        held += p.withheld
        published += not p.withheld
    if changed:
        Prediction.all_objects.bulk_update(changed, ["withheld", "withheld_reason", "locked_at"])
    if visibility_changed:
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
