"""Old big-odds multibets against the small ones, on finished matches.

Used by the staff-only /staff/multibet-report/ page and by
`manage.py multibet_report`. The older 70% of matches calibrate the chances;
slips are then built day by day on the newest 30%, which the calibration never
saw, and graded at the last price synced before kick-off, 1 unit per slip.
"""
from collections import defaultdict
from datetime import timedelta

from django.utils import timezone

from . import multibet_service as mbs
from . import money, pick_engine
from .models import Multibet, Prediction

ENOUGH = 100      # settled slips below this say very little


def _line(name, results):
    """results: [(profit, stated chance or None)] of settled slips, oldest first."""
    n = len(results)
    if not n:
        return f"  {name:24s} no settled slips"
    won = sum(1 for p, _c in results if p > 0)
    profit = sum(p for p, _c in results)
    run = worst = 0
    for p, _c in results:
        run = run + 1 if p < 0 else 0
        worst = max(worst, run)
    stated = [c for _p, c in results if c is not None]
    text = f"  {name:24s} slips {n:4d}  won {won:4d} ({won / n * 100:5.1f}%"
    if stated:
        text += f", expected {sum(stated) / len(stated):5.1f}%"
    text += f")  profit {profit:+7.1f}u  per 100 staked {profit / n * 100:+6.1f}  longest losing run {worst}"
    return text + ("" if n >= ENOUGH else "  [too few to judge]")


def _published():
    """Slips the site really saved before kick-off, tab by tab."""
    out = ["REALLY PUBLISHED (saved before the games)"]
    by_tab = defaultdict(list)
    rows = (Multibet.objects.filter(source="live").order_by("day", "number")
            .prefetch_related("legs__match__home_team", "legs__match__away_team"))
    skipped = 0
    for mb in rows:
        legs = list(mb.legs.all())
        if not legs or any(leg.odds_source != "market" for leg in legs):
            skipped += 1
            continue
        profit = mbs.slip_profit([(mbs.settle_leg(leg), leg.odds) for leg in legs])
        if profit is not None:
            by_tab[mb.tab].append((profit, mb.combined_probability))
    out += [_line(mbs.TAB_LABEL.get(tab, tab), by_tab[tab]) for tab in mbs.TAB_LABEL if by_tab[tab]]
    if len(out) == 1:
        out.append("  none settled yet")
    if skipped:
        out.append(f"  left out: {skipped} slips with a leg that had no real bookmaker price")
    return out


def run_report(days=90, split=0.7):
    """Returns the report as a list of text lines."""
    since = timezone.now() - timedelta(days=days)
    preds, seen = [], set()
    for p in (Prediction.objects
              .filter(source="bzzoiro", match__status="finished", match__kickoff__gte=since,
                      match__home_score__isnull=False, match__away_score__isnull=False)
              .exclude(markets={})
              .select_related("match__home_team", "match__away_team")
              .order_by("match__kickoff", "pk")):
        if p.match_id not in seen:
            seen.add(p.match_id)
            preds.append(p)
    out = [f"MatchPro multibet report - last {days} days, 1 unit per slip", ""] + _published() + [""]
    if len(preds) < 100:
        return out + [f"BACKTEST: only {len(preds)} finished matches; 100 are needed."]

    # Cut between days, so no day is in both parts.
    day_of = lambda p: timezone.localdate(p.match.kickoff)
    first_test_day = day_of(preds[int(len(preds) * split)])
    train = [p for p in preds if day_of(p) < first_test_day]
    by_day = defaultdict(list)
    for p in preds:
        if day_of(p) >= first_test_day:
            by_day[day_of(p)].append(p)
    if not train:
        return out + ["BACKTEST: all matches fall on one day; more days are needed."]
    stats = pick_engine.build_stats(
        (p.markets, p.match.home_team.name, p.match.away_team.name,
         p.match.home_score, p.match.away_score, p.match.league_id) for p in train)

    results, unpriced, singles = defaultdict(list), defaultdict(int), []
    old_picks, best_picks = [], []
    tabs = list(mbs.BIG_TIERS) + list(mbs.SMALL_TIERS)
    for day in sorted(by_day):
        leg_seen = set()
        for picks, rows in zip((old_picks, best_picks), _day_picks(by_day[day], stats)):
            for o in rows:
                profit = mbs.slip_profit([(_grade(o), o["odds"])])
                if profit is not None:
                    picks.append((profit, o["chance"]))
        for tab in tabs:
            for slip in mbs.assemble_tab(tab, by_day[day], stats):
                if any(leg["odds_source"] != "market" for leg in slip["legs"]):
                    unpriced[tab] += 1      # no price, so no profit to measure
                    continue
                graded = [(_grade(leg), leg["odds"]) for leg in slip["legs"]]
                profit = mbs.slip_profit(graded)
                if profit is not None:
                    results[tab].append((profit, slip["combined_probability"]))
                if tab in mbs.SMALL_TIERS:
                    for leg, one in zip(slip["legs"], graded):
                        key = (leg["match_id"], leg["label"])
                        alone = mbs.slip_profit([one])
                        if key not in leg_seen and alone is not None:
                            leg_seen.add(key)
                            singles.append((alone, leg["probability"]))

    out.append(f"BACKTEST - calibrated on {len(train)} older matches, tested on "
               f"{len(preds) - len(train)} newer ones ({len(by_day)} days)")
    for title, group in (("Old", mbs.BIG_TIERS), ("New", mbs.SMALL_TIERS)):
        for tab in group:
            out.append(_line(f"{title}: {mbs.TAB_LABEL[tab]}", results[tab]))
            if unpriced[tab]:
                out.append(f"      plus {unpriced[tab]} slips without real bookmaker prices, not counted")
    out.append(_line("New legs, bet as singles", singles))
    out += ["", "SINGLE PICKS - up to three a day"]
    out.append(_line("Old: money picks", old_picks))
    out.append(_line("New: best picks", best_picks))
    out += ["",
            "Positive 'per 100 staked' = profit before tax. If the new slips are negative over 100+",
            "slips, they lose money and should not be sold or bet on. If 'won' is well below",
            "'expected', the model is too confident."]
    return out


def _day_picks(preds, stats):
    """(old money picks, new best picks) of one day. The old rule: best chance
    x odds at 1.80 to 3.50, up to 12 points above the bookmakers."""
    old, new = [], []
    value = lambda o: money.expected_return(o["chance"], o["odds"], o["draw"] or 0.0)
    for p in preds:
        options = list(money.priced_options(p, stats))
        long = [o for o in options if 1.80 <= o["odds"] <= 3.50 and o["chance"] - 100.0 / o["odds"] <= 12]
        if long:
            old.append(max(long, key=value))
        likely = [o for o in options if money.is_likely(o)]
        if likely:
            new.append(max(likely, key=lambda o: (o["chance"], o["odds"])))
    old = [o for o in old if o["beats_tax"]]
    return (sorted(old, key=value, reverse=True)[:money.PER_DAY],
            sorted(new, key=lambda o: (-o["chance"], -o["odds"]))[:money.PER_DAY])


def _grade(leg):
    m = leg["match"]
    return mbs.grade_selection(leg["market_type"], leg["label"], m.home_score, m.away_score,
                               str(m.home_team), str(m.away_team))
