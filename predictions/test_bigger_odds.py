from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from predictions import bigger_odds, pick_holds
from predictions.models import League, Match, Prediction, Team

MARKETS = {
    "match_result": {"prob_home": 62, "prob_draw": 23, "prob_away": 15},
    "over_under": {"prob_over_15": 82, "prob_over_25": 46, "prob_over_35": 22},
    "btts": {"prob_yes": 47},
}


class ChooseTests(TestCase):
    def test_each_level_respects_its_band(self):
        low = bigger_odds.choose("low", MARKETS, "A", "B")
        medium = bigger_odds.choose("medium", MARKETS, "A", "B")
        high = bigger_odds.choose("high", MARKETS, "A", "B")
        self.assertGreaterEqual(low["chance"], 70)
        self.assertTrue(60 <= medium["chance"] < 70)
        self.assertLess(high["chance"], 50)
        self.assertTrue(Decimal("2.00") <= high["odds"] <= Decimal("3.50"))

    def test_real_price_wins(self):
        high = bigger_odds.choose("high", MARKETS, "A", "B", {"odds": {"over_25_goals": 2.10}})
        self.assertEqual((high["label"], high["odds"], high["real"]), ("Over 2.5 Goals", Decimal("2.1"), True))

    def test_no_contradiction_with_main_tip(self):
        high = bigger_odds.choose("high", MARKETS, "A", "B", taken=["1x2:home"])
        self.assertNotIn(high["cls"], ("1x2:away", "1x2:draw"))
        self.assertFalse(bigger_odds.compatible(["ou:over_2.5", "ou:under_2.5"]))

    def test_no_markets(self):
        self.assertIsNone(bigger_odds.choose("low", {}, "A", "B"))


class CardAndRecordTests(TestCase):
    def setUp(self):
        cache.clear()
        self.league = League.objects.create(name="L", country="")
        self.home = Team.objects.create(name="Alpha", short_name="ALP", league=self.league)
        self.away = Team.objects.create(name="Beta", short_name="BET", league=self.league)

    def make(self, kickoff, **kw):
        match = Match.objects.create(league=self.league, home_team=self.home, away_team=self.away,
                                     kickoff=kickoff, status=kw.pop("status", "scheduled"), **kw)
        return Prediction.all_objects.create(match=match, source="bzzoiro", prediction="Over 1.5 Goals",
                                             market_type="over_under", odds=Decimal("1.22"),
                                             confidence=82, markets=MARKETS)

    def test_card_has_two_levels_and_no_unlikely_tip(self):
        p = self.make(timezone.now() + timedelta(minutes=5))
        pick_holds.evaluate_holds()
        p.refresh_from_db()
        self.assertGreaterEqual(p.alt_confidence, bigger_odds.TIP_MIN)
        self.assertEqual((p.big_label, p.big_confidence), ("", None))
        if timezone.localdate(p.match.kickoff) == timezone.localdate():
            page = self.client.get(p.match.get_absolute_url())
            for level in ("low", "medium"):
                self.assertContains(page, f'data-level="{level}"')
            self.assertNotContains(page, 'data-level="high"')

    def test_frozen_once_locked(self):
        p = self.make(timezone.now() + timedelta(days=2))
        pick_holds.evaluate_holds()
        Prediction.all_objects.filter(pk=p.pk).update(locked_at=p.match.kickoff, big_label="Draw")
        pick_holds.evaluate_holds()
        p.refresh_from_db()
        self.assertEqual(p.big_label, "Draw")

