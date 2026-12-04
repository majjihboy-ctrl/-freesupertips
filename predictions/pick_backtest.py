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
             p.match.home_score, p.match.away_score) for p in qs]
    out = [f"MatchPro pick report - last {days} days"]
    if len(rows) < 100:
        out.append(f"Only {len(rows)} finished matches with stored markets; need 100+. "
                   "Let the importer run longer, or try a larger ?days=, then retry.")
        return out
    cut = int(len(rows) * split)
    train, test = rows[:cut], rows[cut:]
    stats = pe.build_stats(train)
    out.append(f"train {len(train)} matches, test {len(test)} matches (newest 30%)")

    old, new = [], []
    old_mix, new_mix = Counter(), Counter()
    for markets, home, away, hs, as_ in test:
        o = _old_pick(markets, home, away)
        if o:
            old.append((o[2], pe.grade_class(o[0], hs, as_)))
            old_mix[o[0]] += 1
        n = pe.choose_pick(markets, home, away, stats)
        if n:
            new.append((n["probability"], pe.grade_class(n["class"], hs, as_)))
            new_mix[n["class"]] += 1

    for name, picks, mix in (("OLD  most-probable", old, old_mix),
                             ("NEW  calibrated+information", new, new_mix)):
        s = _score(picks)
        if not s:
            out.append(f"{name}: no graded picks")
            continue
        out.append(f"{name}: graded {s['n']}  hit {s['hit']:.1f}%  stated {s['mean_p']:.1f}%  "
                   f"brier {s['brier']:.4f}  (lower is better)")
        out.append("    mix: " + ", ".join(f"{c} {k}" for c, k in mix.most_common(6)))
    out.append("")
    out.append("Calibration (stated vs actual) by class and 10-point probability bin, n>=30:")
    for cls, s in sorted(stats.items(), key=lambda kv: -kv[1]["n"])[:8]:
        line = [f"{b*10}s:{h/n*100:.0f}% (n={n})"
                for b in sorted(s["bins"]) for n, h in [s["bins"][b]] if n >= 30]
        out.append(f"  {cls:14s} everyday {s['hits']/s['n']*100:.0f}%  " + "  ".join(line))
    return out
