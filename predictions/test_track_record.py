import decimal
import re
from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from predictions import track_record
from predictions.models import League, Match, Prediction, Team
from predictions.test_utils import freeze_clock


class OneRecordEverywhereTests(TestCase):
    """The homepage, /results/, /predictions/ and how-it-works must quote the
    same numbers, from one definition, with no row cap."""

    def setUp(self):
        freeze_clock(self)
        cache.clear()
        self.league = League.objects.create(name="Premier League", country="England")
        self.n = 0

    def _finished(self, label, mtype, conf, hs, as_, days_ago=3):
        self.n += 1
        h = Team.objects.create(name=f"Home {self.n}", short_name=f"H{self.n}", league=self.league)
        a = Team.objects.create(name=f"Away {self.n}", short_name=f"A{self.n}", league=self.league)
        m = Match.objects.create(league=self.league, home_team=h, away_team=a, status="finished",
                                 home_score=hs, away_score=as_,
                                 kickoff=timezone.now() - timedelta(days=days_ago))
        Prediction.objects.create(match=m, source="bzzoiro", tip_type="free", prediction=label,
                                  market_type=mtype, odds=decimal.Decimal("1.30"), confidence=conf)
        return m

    def _seed(self):
        # 3 wins, 1 loss at 80%+ ; 1 win, 2 losses below the floor ; 1 void (DNB draw)
        self._finished("Over 1.5 Goals", "over_under", 85, 2, 1)
        self._finished("Over 1.5 Goals", "over_under", 82, 3, 0)
        self._finished("Home Win", "match_result", 90, 2, 0)
        self._finished("Over 2.5 Goals", "over_under", 81, 1, 0)       # loss
        self._finished("Home Win", "match_result", 66, 1, 0)            # win
        self._finished("Away Win", "match_result", 64, 2, 0)            # loss
        self._finished("Home Win", "match_result", 70, 0, 1)            # loss
        m = self._finished("Draw No Bet: Home", "draw_no_bet", 75, 1, 1)  # void
        Prediction.objects.filter(match=m).update(prediction=f"Draw No Bet: {m.home_team.name}")

    def test_summary_definition(self):
        self._seed()
        s = track_record.summary()
        self.assertEqual((s["tips"]["hits"], s["tips"]["losses"], s["tips"]["voids"]), (4, 3, 1))
        self.assertEqual(s["tips"]["total"], 7)
        self.assertEqual(s["tips"]["pct"], 57)
        # the 80%+ record is a SUBSET of the tip record, not a different population
        self.assertEqual((s["calls"]["hits"], s["calls"]["losses"]), (3, 1))
        self.assertLessEqual(s["calls"]["total"], s["tips"]["total"])

    def test_every_page_quotes_the_same_numbers(self):
        self._seed()
        home = self.client.get("/").content.decode()
        results = self.client.get(reverse("results")).content.decode()
        how = self.client.get(reverse("how_it_works")).content.decode()
        calls = self.client.get(reverse("calls")).content.decode()
        self.assertIn("4/7", home)                     # hits/total
        self.assertRegex(home, r"57%")
        self.assertIn("57%", results)
        self.assertIn("4 of 7", how)
        self.assertIn("57%", how)
        # /predictions/: 80%+ subset (3 of 4 = 75%) AND the whole-tip record, both defined
        self.assertIn("75%", calls)
        self.assertIn("3</strong> of <strong>4", calls)
        self.assertRegex(calls, r"All published tips[^<]*<strong>57%</strong> \(4 of 7\)")

    def test_no_row_cap(self):
        for i in range(260):
            self._finished("Over 1.5 Goals", "over_under", 70, 2, 1)
        s = track_record.summary()
        self.assertEqual(s["tips"]["total"], 260)
        results = self.client.get(reverse("results"))
        self.assertEqual(results.context["total"], 260)       # headline counts all 260
        self.assertEqual(len(results.context["predictions"]), 200)  # table shows latest 200
        self.assertContains(results, "latest 200 of 260")

    def test_window_is_the_same_30_days_everywhere(self):
        self._finished("Over 1.5 Goals", "over_under", 85, 2, 1, days_ago=10)
        self._finished("Over 1.5 Goals", "over_under", 85, 2, 1, days_ago=40)   # outside the window
        s = track_record.summary()
        self.assertEqual(s["tips"]["total"], 1)
        self.assertEqual(s["days"], 30)
        self.assertEqual(self.client.get(reverse("results")).context["lookback_days"], 30)

    def test_voids_and_corners_are_excluded(self):
        self._finished("Over 1.5 Goals", "over_under", 85, 2, 1)
        self._finished("Corners Over 9.5", "corners", 85, 2, 1)
        s = track_record.summary()
        self.assertEqual(s["tips"]["total"], 1)

    def test_calls_page_lists_the_published_pick_per_match(self):
        self._seed()
        calls = self.client.get(reverse("calls"), {"date": "all"})
        labels = [r["top"]["label"] for r in calls.context["rows"]]
        self.assertEqual(len(labels), 4)             # one per 80%+ match, none padded
        self.assertEqual(sorted(labels), sorted(["Over 1.5 Goals", "Over 1.5 Goals", "Home Win", "Over 2.5 Goals"]))

    @override_settings(CALLS_MIN_CONFIDENCE=70)
    def test_floor_setting_moves_the_subset_not_the_population(self):
        self._seed()
        s = track_record.summary()
        self.assertEqual(s["tips"]["total"], 7)
        self.assertEqual(s["floor"], 70)
        self.assertGreater(s["calls"]["total"], 4)
