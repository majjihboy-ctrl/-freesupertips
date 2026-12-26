"""End-to-end test of the /accumulator/ multibets page."""
import decimal
import random
from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import League, Match, Prediction, Team
from .test_utils import freeze_clock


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


def _priced(rng):
    """(markets, bookmaker prices that agree with them)"""
    markets = _markets(rng)
    goals = markets["over_under"]
    odds = {f"over_{n}_goals": round(100 / goals[f"prob_over_{n}"], 2) for n in (15, 25, 35)}
    odds["btts_yes"] = round(100 / markets["btts"]["prob_yes"], 2)
    return markets, {"odds": odds}


class AccumulatorViewTests(TestCase):
    def setUp(self):
        freeze_clock(self)
        rng = random.Random(7)
        leagues = [League.objects.create(name=f"Test League {n}", country="Nowhere") for n in range(5)]
        today = timezone.localtime().date()
        day_start = timezone.make_aware(datetime.combine(today, datetime.min.time()))
        for i in range(50):
            league = leagues[i % 5]
            markets, prices = _priced(rng)
            home = Team.objects.create(name=f"Home {i}", short_name=f"H{i:02d}", league=league)
            away = Team.objects.create(name=f"Away {i}", short_name=f"A{i:02d}", league=league)
            match = Match.objects.create(
                league=league, home_team=home, away_team=away, status="scheduled",
                kickoff=day_start + timedelta(hours=15, minutes=i % 23), market_odds=prices,
            )
            Prediction.objects.create(
                match=match, source="bzzoiro", tip_type="free", prediction="Home Win",
                odds=decimal.Decimal("1.50"), confidence=70, markets=markets,
            )

    def test_default_tab_has_short_slips(self):
        response = self.client.get(reverse("accumulator"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["active_tab"], "double")
        multibets = response.context["multibets"]
        self.assertTrue(1 <= len(multibets) <= 6)
        for mb in multibets:
            self.assertEqual(mb["price"]["basis"], "market")
            product = 1.0
            for leg in mb["legs"]:
                product *= leg["probability"] / 100.0
            self.assertAlmostEqual(mb["combined_probability"], product * 100, delta=0.2)
        self.assertContains(response, "Multibet #1")
        self.assertNotContains(response, "22Bet")
        self.assertContains(response, "Bet on Mozzart")

    def test_retired_and_unknown_tabs_fall_back_to_the_first_tab(self):
        for tab in ("mega", "gg", "banker", "ten", "fifty", "nonsense"):
            response = self.client.get(reverse("accumulator"), {"tab": tab})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["active_tab"], "double", tab)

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
        self.assertNotIn("tax line", html)
        for gone in ("Weakest leg:", "Play it only if", "mb-overview", "result-badge"):
            self.assertNotIn(gone, html)

    def _slips(self, tab):
        return self.client.get(reverse("accumulator"), {"tab": tab}).context["multibets"]

    def test_every_tab_stays_in_its_odds_window_and_uses_a_match_once(self):
        for tab, (lo, hi) in {"double": (1.8, 2.5), "treble": (2.5, 4.0)}.items():
            slips = self._slips(tab)
            self.assertTrue(slips, tab)
            used = set()
            for mb in slips:
                self.assertTrue(lo <= mb["price"]["headline"] <= hi, f"{tab}: {mb['price']['headline']}")
                ids = [leg["match_id"] for leg in mb["legs"]]
                self.assertEqual(len(set(ids)), len(ids))
                self.assertFalse(used & set(ids), f"{tab}: a match is reused across slips")
                used |= set(ids)
                self.assertTrue(all(leg["market_type"] != "double_chance" for leg in mb["legs"]), tab)

    def test_the_rebuild_button_is_gone(self):
        staff = get_user_model().objects.create_user("boss", password="pw", is_staff=True)
        self.client.force_login(staff)
        self.assertNotContains(self.client.get(reverse("accumulator")), "Rebuild today")
        self.assertEqual(self.client.post(reverse("accumulator"), {"rebuild": "1"}).status_code, 200)
