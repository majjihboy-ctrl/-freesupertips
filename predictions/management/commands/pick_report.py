"""Backtest the odds-free picker against the old highest-probability picker.

    python manage.py pick_report --days 240

Matches are sorted by kick-off; the first 70% calibrate, the newest 30% are
the test. The new picker only ever sees the training slice, so the comparison
is out of sample. Run it BEFORE trusting the new picks, and read the market mix:
the aim is a hit rate that holds up with fewer generic Over 1.5 picks.
"""
from collections import Counter
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from predictions import pick_engine as pe
from predictions.market_picks import extract_family_selections
from predictions.models import Prediction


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


class Command(BaseCommand):
    help = "Out-of-sample comparison of the old and new pick rules."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=pe.LOOKBACK_DAYS)
        parser.add_argument("--split", type=float, default=0.7)

    def handle(self, *args, **opts):
        since = timezone.now() - timedelta(days=opts["days"])
        qs = (Prediction.objects
              .filter(source="bzzoiro", match__status="finished", match__kickoff__gte=since,
                      match__home_score__isnull=False, match__away_score__isnull=False)
              .exclude(markets={})
              .select_related("match__home_team", "match__away_team")
              .order_by("match__kickoff"))
        rows = [(p.markets, p.match.home_team.name, p.match.away_team.name,
                 p.match.home_score, p.match.away_score) for p in qs]
        if len(rows) < 100:
            self.stdout.write(f"Only {len(rows)} finished matches with stored markets; need 100+. "
                              "Let the importer run longer, then retry.")
            return
        cut = int(len(rows) * opts["split"])
        train, test = rows[:cut], rows[cut:]
        stats = pe.build_stats(train)
        self.stdout.write(f"train {len(train)} matches, test {len(test)} matches")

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

        for name, picks, mix in (("OLD  most-probable", old, old_mix), ("NEW  calibrated+information", new, new_mix)):
            s = _score(picks)
            if not s:
                self.stdout.write(f"{name}: no graded picks")
                continue
            self.stdout.write(
                f"{name}: graded {s['n']}  hit {s['hit']:.1f}%  stated {s['mean_p']:.1f}%  "
                f"brier {s['brier']:.4f}  (lower is better)")
            top = ", ".join(f"{c} {k}" for c, k in mix.most_common(6))
            self.stdout.write(f"    mix: {top}")
        self.stdout.write("\nCalibration of the newest-bin statements (stated vs actual), all classes:")
        for cls, s in sorted(stats.items(), key=lambda kv: -kv[1]["n"])[:8]:
            line = []
            for b in sorted(s["bins"]):
                n, h = s["bins"][b]
                if n >= 30:
                    line.append(f"{b*10}s:{h/n*100:.0f}% (n={n})")
            self.stdout.write(f"  {cls:14s} everyday {s['hits']/s['n']*100:.0f}%  " + "  ".join(line))
