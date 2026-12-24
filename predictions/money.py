"""Money picks: a few tips a day chosen for what they pay after tax.

Kenyan tax on a football bet (Finance Acts 2025 and 2026): 5% of the deposit,
then 5% of what the bookmaker pays out. Depositing 1,000 to stake it once and
withdraw returns 1,000 x 0.95 x odds x 0.95, so a bet only breaks even over
time when chance x odds is at least 1 / 0.9025 = 1.108.

A pick must have real bookmaker odds from MIN_ODDS to MAX_ODDS, and a chance
that is not wildly above the market's own (a big gap usually means the model is
missing news, not that the price is a gift). Up to PER_DAY picks beat the tax.
When none does, the closest one is still shown, marked as not beating it, so a
day with matches never has an empty page.
"""
from datetime import datetime, timedelta
from decimal import Decimal

from django.core.cache import cache
from django.utils import timezone

from . import bigger_odds, pick_engine
from .market_data import price_for_pick
from .models import MoneyPick, Prediction

DEPOSIT_TAX = 0.05
PAYOUT_TAX = 0.05
STAKE = 1000                 # KSh deposited per pick in every example
KEEP = (1 - DEPOSIT_TAX) * (1 - PAYOUT_TAX)
MIN_RETURN = 1 / KEEP        # chance x odds needed to break even after tax
MIN_ODDS, MAX_ODDS = 1.80, 3.50
MAX_GAP = 12.0               # points the model may sit above the bookmaker's implied chance
PER_DAY = 3


def take_home(odds, stake=STAKE):
    """KSh back in hand when a bet of `stake` deposited wins, after both taxes."""
    return int(stake * KEEP * float(odds) + 0.5)


def profit(odds, hit, stake=STAKE):
    """Profit in KSh. hit: True, False or None (void: the stake comes back)."""
    if hit is False:
        return -stake
    return take_home(odds if hit else 1, stake) - stake


def _bounds(day):
    start = timezone.make_aware(datetime.combine(day, datetime.min.time()))
    return start, start + timedelta(days=1)


def _options(p, stats):
    """Every selection of one match that could be its money pick."""
    m = p.match
    home, away = m.home_team.name, m.away_team.name
    # The card's own tips: same chance for the same bet, never a contradiction.
    shown = {}
    for label, market_type, chance in ((p.prediction, p.market_type, p.confidence),
                                       (p.alt_label, p.alt_market_type, p.alt_confidence),
                                       (p.big_label, p.big_market_type, p.big_confidence)):
        cls = pick_engine.selection_class(market_type, label, home, away) if label else None
        if cls and chance:
            shown[cls] = chance
    for market_type, label, _raw, prob, cls in pick_engine.calibrated_selections(
            p.markets, home, away, stats, m.league_id):
        if cls not in shown and (pick_engine.xg_conflict(cls, p.markets)
                                 or not bigger_odds.compatible(list(shown) + [cls])):
            continue
        chance = int(shown.get(cls, prob) + 0.5)
        price = price_for_pick(m.market_odds, market_type, label, home, away)
        odds = round(price or 100.0 / max(chance, 1), 2)
        if not MIN_ODDS <= odds <= MAX_ODDS:
            continue
        if price and chance - 100.0 / price > MAX_GAP:
            continue
        value = chance / 100.0 * odds
        yield {"match": m, "label": label, "market_type": market_type, "chance": chance, "odds": odds,
               "real": bool(price), "value": value, "beats_tax": bool(price) and value >= MIN_RETURN}


def choose(day, exclude=()):
    """Best option of each upcoming match on `day`, best return first; real
    prices always rank above model prices."""
    start, end = _bounds(day)
    stats = pick_engine.load_stats()
    rows = []
    for p in (Prediction.objects
              .filter(source="bzzoiro", match__status="scheduled", match__kickoff__gte=max(start, timezone.now()),
                      match__kickoff__lt=end)
              .exclude(match_id__in=list(exclude))
              .select_related("match__league", "match__home_team", "match__away_team")):
        options = list(_options(p, stats))
        if options:
            rows.append(max(options, key=lambda o: (o["real"], o["value"], o["chance"])))
    rows.sort(key=lambda o: (not o["real"], -o["value"], -o["chance"], o["match"].pk))
    return rows


def _shortlist(rows, slots):
    return [r for r in rows if r["beats_tax"]][:slots]


def save_today():
    """Fill today's free places. Saved picks are never changed or removed."""
    day = timezone.localdate()
    if not cache.add(f"money-picks-lock-{day}", 1, 60):
        return
    try:
        saved = list(MoneyPick.objects.filter(day=day))
        slots = PER_DAY - sum(1 for s in saved if s.beats_tax)
        if slots <= 0:
            return
        rows = choose(day, exclude=[s.match_id for s in saved])
        new = _shortlist(rows, slots)
        if not new and not saved:
            new = rows[:1]
        MoneyPick.objects.bulk_create([
            MoneyPick(match=r["match"], day=day, label=r["label"], market_type=r["market_type"], chance=r["chance"],
                      odds=Decimal(str(r["odds"])), real=r["real"], beats_tax=r["beats_tax"]) for r in new
        ], ignore_conflicts=True)
    finally:
        cache.delete(f"money-picks-lock-{day}")


def _saved_row(s):
    m = s.match
    hit, settled = None, False
    if m.status == "finished" and m.home_score is not None and m.away_score is not None:
        cls = pick_engine.selection_class(s.market_type, s.label, m.home_team.name, m.away_team.name)
        hit, settled = pick_engine.grade_class(cls, m.home_score, m.away_score), True
    return {"match": m, "label": s.label, "market_type": s.market_type, "chance": s.chance, "odds": float(s.odds),
            "real": s.real, "beats_tax": s.beats_tax, "hit": hit, "settled": settled}


def _saved(**where):
    return [_saved_row(s) for s in MoneyPick.objects.filter(**where).select_related(
        "match__league", "match__home_team", "match__away_team").order_by("-beats_tax", "match__kickoff")]


def picks_for(day):
    """Rows for the page. Today is saved; later days are a preview."""
    today = timezone.localdate()
    if day == today:
        rows = _saved(day=day)
        if sum(1 for r in rows if r["beats_tax"]) < PER_DAY and cache.add(f"money-picks-check-{day}", 1, 300):
            save_today()
            rows = _saved(day=day)
    elif day < today:
        rows = _saved(day=day)
    else:
        found = choose(day)
        rows = _shortlist(found, PER_DAY) or found[:1]
    for r in rows:
        r["back"] = take_home(r["odds"])
        r["gain"] = r["back"] - STAKE
        r["need"] = int(100 * MIN_RETURN / r["odds"] + 0.999)
        r["result"] = profit(r["odds"], r["hit"]) if r.get("settled") else None
    return rows


def match_ids(day):
    return set(MoneyPick.objects.filter(day=day).values_list("match_id", flat=True))


def running_profit(days=30):
    """{"profit", "picks"}: KSh won or lost on every settled pick, after tax."""
    rows = [r for r in _saved(day__gt=timezone.localdate() - timedelta(days=days)) if r["settled"]]
    return {"profit": sum(profit(r["odds"], r["hit"]) for r in rows), "picks": len(rows), "days": days}
