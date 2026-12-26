"""Money picks: a few tips a day chosen for what they pay after tax.

Kenyan tax on a football bet (Finance Acts 2025 and 2026): 5% of the deposit,
then 5% of what the bookmaker pays out. Depositing 1,000 to stake it once and
withdraw returns 1,000 x 0.95 x odds x 0.95, so a bet only breaks even over
time when chance x odds is at least 1 / 0.9025 = 1.108. In draw no bet a draw
only returns the stake, so that part of the return counts as 1.00.

A pick must have real bookmaker odds from MIN_ODDS to MAX_ODDS, and a chance
that is not wildly above the market's own (a big gap usually means the model is
missing news, not that the price is a gift). Up to PER_DAY picks beat the tax.
When none does, the closest one is still shown, marked as not beating it, so a
day with matches never has an empty page.
"""
import math
from datetime import datetime, timedelta
from decimal import Decimal

from django.core.cache import cache
from django.utils import timezone

from . import bigger_odds, pick_engine
from .market_data import price_for_pick
from .models import MoneyPick, Prediction

DEPOSIT_TAX = 0.05
PAYOUT_TAX = 0.05
KEEP = (1 - DEPOSIT_TAX) * (1 - PAYOUT_TAX)
MIN_RETURN = 1 / KEEP        # chance x odds needed to break even after tax
MIN_ODDS, MAX_ODDS = 1.80, 3.50
MAX_GAP = 12.0               # points the model may sit above the bookmaker's implied chance
PER_DAY = 3
MIN_SHOWN_ODDS = 1.20        # below this one loss eats a dozen wins: never listed


def draw_chance(market_type, markets):
    """The chance (0-100) that the stake is only handed back: the draw for a
    draw-no-bet pick, nothing for other bets. None when it is not known."""
    if market_type != "draw_no_bet":
        return 0.0
    try:
        return float(markets["match_result"]["prob_draw"])
    except (KeyError, TypeError, ValueError):
        return None


def expected_return(chance, odds, draw=0.0):
    """Average paid back per 1 staked, before tax. A draw-no-bet chance is the
    chance of winning when the match is NOT drawn; a draw returns the stake."""
    draw /= 100.0
    return (1 - draw) * chance / 100.0 * float(odds) + draw


def beats_tax(chance, odds, real=True, draw=0.0):
    if not (real and chance and odds) or draw is None:
        return False
    return expected_return(chance, odds, draw) >= MIN_RETURN


def lowest_odds(chance, draw=0.0):
    """The smallest price at which this chance still breaks even after tax."""
    if not chance or draw is None or draw >= 100:
        return None
    draw /= 100.0
    return math.ceil((MIN_RETURN - draw) / ((1 - draw) * chance / 100.0) * 100 - 1e-9) / 100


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
        draw = draw_chance(market_type, p.markets)
        value = expected_return(chance, odds, draw or 0.0)
        yield {"match": m, "label": label, "market_type": market_type, "chance": chance, "odds": odds,
               "real": bool(price), "value": value, "draw": draw,
               "beats_tax": beats_tax(chance, odds, price, draw)}


def best_option(p, stats):
    options = list(_options(p, stats))
    return max(options, key=lambda o: (o["real"], o["value"], o["chance"])) if options else None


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
        option = best_option(p, stats)
        if option:
            rows.append(option)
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
    hit = None
    if m.status == "finished" and m.home_score is not None and m.away_score is not None:
        cls = pick_engine.selection_class(s.market_type, s.label, m.home_team.name, m.away_team.name)
        hit = pick_engine.grade_class(cls, m.home_score, m.away_score)
    # Until kick-off the page shows today's price, so a pick whose price has
    # dropped is marked at once; after it, the price the pick was saved at.
    odds, real, good = float(s.odds), s.real, s.beats_tax
    markets = None
    if s.market_type == "draw_no_bet":
        markets = Prediction.all_objects.filter(match=m).values_list("markets", flat=True).first()
    draw = draw_chance(s.market_type, markets)
    if m.status == "scheduled" and m.kickoff > timezone.now():
        price = price_for_pick(m.market_odds, s.market_type, s.label, m.home_team.name, m.away_team.name)
        if price:
            odds, real, good = round(price, 2), True, beats_tax(s.chance, price, draw=draw)
    return {"match": m, "label": s.label, "market_type": s.market_type, "chance": s.chance, "odds": odds,
            "draw": draw, "real": real, "beats_tax": good, "saved_good": s.beats_tax, "hit": hit, "order": s.pk}


def _saved(**where):
    return [_saved_row(s) for s in MoneyPick.objects.filter(**where).select_related(
        "match__league", "match__home_team", "match__away_team").order_by("-beats_tax", "match__kickoff")]


def row_for(saved):
    """One saved pick with every number the page shows."""
    return _priced(_saved_row(saved))


def _priced(r):
    r["lowest"] = lowest_odds(r["chance"], r["draw"])
    return r


def picks_for(day):
    """Rows for the page. Today is saved; later days are a preview."""
    today = timezone.localdate()
    if day == today:
        rows = _saved(day=day)
        if sum(1 for r in rows if r["saved_good"]) < PER_DAY and cache.add(f"money-picks-check-{day}", 1, 300):
            save_today()
            rows = _saved(day=day)
    elif day < today:
        rows = _saved(day=day)
    else:
        found = choose(day)
        rows = _shortlist(found, PER_DAY) or found[:1]
        for i, r in enumerate(rows):
            r["order"] = i
    return [_priced(r) for r in rows]
