"""Backtest of the odds-free picker against the old highest-probability picker.

Used by `manage.py pick_report` and by the staff-only /staff/pick-report/ page.
Matches are sorted by kick-off; the first 70% calibrate, the newest 30% are the
test. The new picker only sees the training slice, so the comparison is out of
sample.
"""
from collections import Counter
from datetime import timedelta

from django.utils import timezone

from . import pick_engine as pe
from .market_picks import extract_family_selections
from .models import Prediction


def _old_pick(markets, home, away):
    """The previous rule: the single most probable gradable selection."""
    best = None
    for mt, label, prob in extract_family_selections(markets, home, away):
        if mt not in pe.GRADABLE_MARKETS or prob is None:
            continue
        cls = pe.selection_class(mt, label, home, away)
        if cls and (best is None or prob > best[2]):
            best = (cls, label, prob)
    return best


def _score(picks):
    graded = [(p, hit) for p, hit in picks if hit is not None]
    n = len(graded)
    if not n:
        return None
    hits = sum(1 for _, h in graded if h)
    brier = sum((p / 100.0 - (1 if h else 0)) ** 2 for p, h in graded) / n
    return {"n": n, "hit": hits / n * 100, "mean_p": sum(p for p, _ in graded) / n, "brier": brier}


def roi_report(days=60):
    """Profit of the PUBLISHED picks, 1 unit each, at the closing price (the
    last consensus odds synced before kickoff) and at the price when the pick
    was set. Also the closing-line value: how often, and by how much, the pick
    price beat the closing price -- the standard test of whether a tipster
    finds value or just backs favourites. Returns a list of text lines."""
    from collections import defaultdict
    from .market_data import price_for_pick
    since = timezone.now() - timedelta(days=days)
    qs = (Prediction.objects
          .filter(source="bzzoiro", match__status="finished", match__kickoff__gte=since,
                  match__home_score__isnull=False, match__away_score__isnull=False)
          .select_related("match__home_team", "match__away_team", "match__league"))
    out = [f"PROFIT CHECK - published picks, last {days} days, 1 unit per pick"]
    groups = defaultdict(lambda: {"n": 0, "priced": 0, "hits": 0, "stake": 0, "profit": 0.0, "odds": 0.0})
    pick_rows, clv = 0, []
    graded = 0
    for p in qs:
        m = p.match
        home, away = m.home_team.name, m.away_team.name
        cls = pe.selection_class(p.market_type, p.prediction, home, away)
        hit = pe.grade_class(cls, m.home_score, m.away_score)
        if cls is None:
            continue
        graded += 1
        close = price_for_pick(m.market_odds, p.market_type, p.prediction, home, away)
        for key in ("ALL", f"market {p.market_type}",
                    f"chance {min(int(p.confidence or 0) // 10 * 10, 90)}s"):
            g = groups[key]
            g["n"] += 1
            if close is None:
                continue
            g["priced"] += 1
            if hit is None:  # draw-no-bet push: stake returned
                continue
            g["stake"] += 1
            g["odds"] += close
            g["hits"] += 1 if hit else 0
            g["profit"] += (close - 1.0) if hit else -1.0
        if p.pick_price and close and p.pick_price_label == p.prediction:
            pick_rows += 1
            clv.append(float(p.pick_price) / close - 1.0)
    if not graded:
        out.append("No finished, gradable picks in this window yet.")
        return out
    out.append("(closing price = last odds synced before kickoff; double chance and draw no bet "
               "are derived from 1X2 prices; corners have no price and are left out)")
    for key in sorted(groups, key=lambda k: (k != "ALL", k)):
        g = groups[key]
        if not g["stake"]:
            out.append(f"  {key:22s} picks {g['n']:4d}  priced 0 -- no market prices")
            continue
        roi = g["profit"] / g["stake"] * 100
        out.append(f"  {key:22s} picks {g['n']:4d}  priced {g['priced']:4d}  hit {g['hits']/g['stake']*100:5.1f}%  "
                   f"avg odds {g['odds']/g['stake']:.2f}  profit {g['profit']:+7.1f}u  ROI {roi:+6.1f}%")
    if clv:
        beat = sum(1 for c in clv if c > 0)
        out.append(f"  closing-line value: {len(clv)} picks with both prices, pick price beat the close "
                   f"{beat/len(clv)*100:.0f}% of the time, average {sum(clv)/len(clv)*100:+.1f}%")
    else:
        out.append("  closing-line value: not enough picks with a price at pick time yet "
                   "(recorded from this release on)")
    out.append("  Read it this way: a high hit rate with a negative ROI means the picks are "
               "favourites priced too short to profit from.")
    return out


def run_report(days=pe.LOOKBACK_DAYS, split=0.7):
    """Returns the report as a list of text lines."""
    since = timezone.now() - timedelta(days=days)
    qs = (Prediction.objects
          .filter(source="bzzoiro", match__status="finished", match__kickoff__gte=since,
                  match__home_score__isnull=False, match__away_score__isnull=False)
          .exclude(markets={})
          .select_related("match__home_team", "match__away_team")
          .order_by("match__kickoff"))
    rows = [(p.markets, p.match.home_team.name, p.match.away_team.name,
             p.match.home_score, p.match.away_score, p.match.league_id) for p in qs]
    out = [f"MatchPro pick report - last {days} days", ""]
    out += roi_report(min(days, 90))
    out.append("")
    if len(rows) < 100:
        out.append(f"Only {len(rows)} finished matches with stored markets; need 100+ for the "
                   "picker backtest. Let the importer run longer, or try a larger ?days=, then retry.")
        return out
    cut = int(len(rows) * split)
    train, test = rows[:cut], rows[cut:]
    stats = pe.build_stats(train)
    out.append(f"PICKER BACKTEST - train {len(train)} matches, test {len(test)} matches (newest 30%)")

    variants = (
        ("OLD  most-probable", None),
        ("A    calibrated+information", dict(league=False, use_xg=False)),
        ("B    A + per-league calibration", dict(league=True, use_xg=False)),
        ("C    B + xG check (live rule)", dict(league=True, use_xg=True)),
    )
    for name, opts in variants:
        picks, mix = [], Counter()
        for markets, home, away, hs, as_, league in test:
            if opts is None:
                o = _old_pick(markets, home, away)
                if o:
                    picks.append((o[2], pe.grade_class(o[0], hs, as_)))
                    mix[o[0]] += 1
                continue
            n = pe.choose_pick(markets, home, away, stats,
                               league=league if opts["league"] else None, use_xg=opts["use_xg"])
            if n:
                picks.append((n["probability"], pe.grade_class(n["class"], hs, as_)))
                mix[n["class"]] += 1
        s = _score(picks)
        if not s:
            out.append(f"{name}: no graded picks")
            continue
        out.append(f"{name}: graded {s['n']}  hit {s['hit']:.1f}%  stated {s['mean_p']:.1f}%  "
                   f"brier {s['brier']:.4f}  (lower is better)")
        out.append("    mix: " + ", ".join(f"{c} {k}" for c, k in mix.most_common(6)))

    # What the xG check changed, head to head on the matches where it mattered.
    changed = []
    for markets, home, away, hs, as_, league in test:
        b = pe.choose_pick(markets, home, away, stats, league=league, use_xg=False)
        c = pe.choose_pick(markets, home, away, stats, league=league, use_xg=True)
        if b and c and b["class"] != c["class"]:
            changed.append((pe.grade_class(b["class"], hs, as_), pe.grade_class(c["class"], hs, as_)))
    pairs = [(x, y) for x, y in changed if x is not None and y is not None]
    if pairs:
        out.append(f"xG check swapped the pick in {len(changed)} test matches: the swapped-out pick "
                   f"won {sum(x for x, _ in pairs)}/{len(pairs)}, the replacement won "
                   f"{sum(y for _, y in pairs)}/{len(pairs)}.")
    else:
        out.append("xG check did not change any pick in the test matches.")
    out.append("If C is not at least level with B, set PICK_USE_XG=False; if B is worse than A, "
               "set PICK_LEAGUE_CALIBRATION=False (Vercel environment variables).")
    out.append("")
    out.append("Calibration (stated vs actual) by class and 10-point probability bin, n>=30:")
    for cls, s in sorted(stats.items(), key=lambda kv: -kv[1]["n"])[:8]:
        line = [f"{b*10}s:{h/n*100:.0f}% (n={n})"
                for b in sorted(s["bins"]) for n, h in [s["bins"][b]] if n >= 30]
        out.append(f"  {cls:14s} everyday {s['hits']/s['n']*100:.0f}%  " + "  ".join(line))
    return out
