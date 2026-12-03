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

    def test_page_shows_distinct_multibets_without_forcing_a_count(self):
        response = self.client.get(reverse("accumulator"))
        self.assertEqual(response.status_code, 200)
        multibets = response.context["multibets"]
        self.assertTrue(1 <= len(multibets) <= 10)   # up to 10, never forced
        seen = set()
        for mb in multibets:
            ids = [leg["match_id"] for leg in mb["legs"]]
            self.assertEqual(len(ids), len(set(ids)))
            picks = {(leg["match_id"], leg["market_type"], leg["label"]) for leg in mb["legs"]}
            self.assertFalse(seen & picks, "same pick used in two multibets")
            seen |= picks
            self.assertTrue(1 <= len(ids) <= 20)
            self.assertTrue(all(float(leg["odds"]) <= 1.4 for leg in mb["legs"]))
            self.assertTrue(4.0 <= mb["combined_odds"] <= 5.0)
        self.assertContains(response, "Multibet #1")
        self.assertContains(response, "Place on 22Bet")
        self.assertContains(response, "Place on Mozzart")

    def test_every_tab_obeys_the_rules_and_single_market_tabs_stay_pure(self):
        expected_market = {"1x2": "match_result", "gg": "btts", "goals": "over_under",
                           "corners": "corners", "dnb": "draw_no_bet"}
        built = 0
        for tab, market in expected_market.items():
            response = self.client.get(reverse("accumulator"), {"tab": tab})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(any(t["active"] and t["slug"] == tab for t in response.context["tabs"]))
            seen = set()
            for mb in response.context["multibets"]:
                built += 1
                ids = [leg["match_id"] for leg in mb["legs"]]
                self.assertEqual(len(ids), len(set(ids)))
                picks = {(leg["match_id"], leg["market_type"], leg["label"]) for leg in mb["legs"]}
                self.assertFalse(seen & picks, "same pick used in two multibets")
                seen |= picks
                self.assertGreaterEqual(len(ids), 2)
                self.assertTrue(4.0 <= mb["combined_odds"] <= 5.0)
                self.assertTrue(all(leg["market_type"] == market for leg in mb["legs"]),
                                f"{tab}: mixed markets in one multibet")
        self.assertGreater(built, 0)

    def test_mega_tab_only_appears_when_safe_legs_can_reach_it(self):
        # Mega combines every market (up to 30 legs) under the same 1.4 ceiling;
        # it is allowed to be empty -- nothing is forced.
        response = self.client.get(reverse("accumulator"), {"tab": "mega"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.context["min_odds"], response.context["max_odds"]), (200.0, 250.0))
        seen = set()
        for mb in response.context["multibets"]:
            ids = [leg["match_id"] for leg in mb["legs"]]
            picks = {(leg["match_id"], leg["market_type"], leg["label"]) for leg in mb["legs"]}
            self.assertFalse(seen & picks, "same pick used in two multibets")
            seen |= picks
            self.assertTrue(200 <= mb["combined_odds"] <= 250)
            self.assertTrue(len(ids) <= 30)
            self.assertTrue(all(float(leg["odds"]) <= 1.4 for leg in mb["legs"]))

    def test_unknown_tab_falls_back_to_mix(self):
        response = self.client.get(reverse("accumulator"), {"tab": "nonsense"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["active_tab"], "mix")

    def test_page_renders_when_there_are_no_fixtures(self):
        Prediction.objects.all().delete()
        response = self.client.get(reverse("accumulator"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "multibets today")

    def test_compact_summary_risk_and_collapsible_legs(self):
        response = self.client.get(reverse("accumulator"))
        html = response.content.decode()
        n = len(response.context["multibets"])
        # overview table lists every multibet and links to its card
        if n > 1:
            self.assertEqual(html.count('class="mb-overview-row"'), n)
            self.assertIn('href="#multibet-1"', html)
        # every card has the stats strip, a plain-language risk label and collapsible legs
        self.assertEqual(html.count('class="mb-stats"'), n)
        self.assertEqual(html.count('<details class="mb-legs"'), n)
        self.assertEqual(html.count(" open>"), 1)  # only the first card opens by default for the public
        self.assertIn("Expected to land", html)
        self.assertRegex(html, r"(Medium|High|Very high) risk")
        self.assertIn("Weakest leg:", html)
        # no results leak to the public page
        self.assertNotIn("result-badge", html)
