"""End-to-end test of the /accumulator/ multibets page."""
import decimal
import random
from datetime import datetime, timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import League, Match, Prediction, Team


def _markets(rng):
    return {
        "match_result": {"prob_home": rng.uniform(40, 80), "prob_draw": rng.uniform(10, 25),
                         "prob_away": rng.uniform(5, 30)},
        "btts": {"prob_yes": rng.uniform(30, 80)},
        "over_under": {"prob_over_15": rng.uniform(60, 92), "prob_over_25": rng.uniform(35, 75),
                       "prob_over_35": rng.uniform(15, 50)},
        "corners": {"prob_over_85": rng.uniform(50, 85), "prob_over_95": rng.uniform(40, 75),
                    "prob_over_105": rng.uniform(25, 65)},
        "draw_no_bet": {"prob_home": rng.uniform(40, 90)},
    }


class AccumulatorViewTests(TestCase):
    def setUp(self):
        rng = random.Random(7)
        league = League.objects.create(name="Test League", country="Nowhere")
        today = timezone.localtime().date()
        day_start = timezone.make_aware(datetime.combine(today, datetime.min.time()))
        for i in range(50):
            home = Team.objects.create(name=f"Home {i}", short_name=f"H{i:02d}", league=league)
            away = Team.objects.create(name=f"Away {i}", short_name=f"A{i:02d}", league=league)
            match = Match.objects.create(
                league=league, home_team=home, away_team=away, status="scheduled",
                kickoff=day_start + timedelta(hours=1, minutes=i % 23),
            )
            Prediction.objects.create(
                match=match, source="bzzoiro", tip_type="free", prediction="Home Win",
                odds=decimal.Decimal("1.50"), confidence=70, markets=_markets(rng),
            )

    def test_default_tab_pays_ten_or_more(self):
        response = self.client.get(reverse("accumulator"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["active_tab"], "ten")
        multibets = response.context["multibets"]
        self.assertTrue(1 <= len(multibets) <= 3)
        for mb in multibets:
            self.assertGreaterEqual(mb["price"]["headline"], 10)
            product = 1.0
            for leg in mb["legs"]:
                product *= leg["probability"] / 100.0
            self.assertAlmostEqual(mb["combined_probability"], product * 100, delta=0.2)
        self.assertContains(response, "Multibet #1")
        self.assertNotContains(response, "22Bet")
        self.assertContains(response, "Bet on Mozzart")

    def test_retired_and_unknown_tabs_fall_back_to_the_first_tab(self):
        for tab in ("mega", "gg", "banker", "nonsense"):
            response = self.client.get(reverse("accumulator"), {"tab": tab})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["active_tab"], "ten", tab)

    def test_page_renders_when_there_are_no_fixtures(self):
        Prediction.objects.all().delete()
        response = self.client.get(reverse("accumulator"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "multibets today")

    def test_public_slips_are_clean(self):
        response = self.client.get(reverse("accumulator"))
        html = response.content.decode()
        n = len(response.context["multibets"])
        self.assertEqual(html.count('class="slip-head"'), n)
        self.assertEqual(html.count("Lowest odds"), n)
        for gone in ("Weakest leg:", "Play it only if", "mb-overview", "result-badge"):
            self.assertNotIn(gone, html)

    def _slips(self, tab):
        return self.client.get(reverse("accumulator"), {"tab": tab}).context["multibets"]

    def test_every_tab_stays_in_its_odds_window_and_uses_a_match_once(self):
        for tab, (lo, hi) in {"ten": (10, 20), "twenty": (20, 50), "fifty": (50, 150)}.items():
            slips = self._slips(tab)
            self.assertTrue(slips, tab)
            used = set()
            for mb in slips:
                self.assertTrue(lo <= mb["price"]["headline"] <= hi * 1.02, f"{tab}: {mb['price']['headline']}")
                ids = [leg["match_id"] for leg in mb["legs"]]
                self.assertEqual(len(set(ids)), len(ids))
                self.assertFalse(used & set(ids), f"{tab}: a match is reused across slips")
                used |= set(ids)
                self.assertTrue(all(leg["market_type"] != "double_chance" for leg in mb["legs"]), tab)
