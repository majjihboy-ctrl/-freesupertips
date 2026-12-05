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

    def test_default_tab_is_the_banker_tier(self):
        response = self.client.get(reverse("accumulator"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["active_tab"], "banker")
        multibets = response.context["multibets"]
        self.assertTrue(1 <= len(multibets) <= 3)   # never forced, at most 3
        seen_matches = set()
        for mb in multibets:
            ids = [leg["match_id"] for leg in mb["legs"]]
            self.assertEqual(len(ids), 2)
            self.assertFalse(seen_matches & set(ids), "a match is used once per tier")
            seen_matches |= set(ids)
            self.assertTrue(all(leg["probability"] >= 72 for leg in mb["legs"]))
            self.assertTrue(all(leg["market_type"] != "double_chance" for leg in mb["legs"]))
            self.assertTrue(1.48 <= mb["price"]["fair_odds"] <= 2.32, mb["price"]["fair_odds"])  # pays something
            product = 1.0
            for leg in mb["legs"]:
                product *= leg["probability"] / 100.0
            self.assertAlmostEqual(mb["combined_probability"], product * 100, delta=0.2)
            # odds-free price: fair odds are 100 / combined probability
            self.assertAlmostEqual(mb["price"]["fair_odds"], 100 / mb["combined_probability"], delta=0.02)
        self.assertContains(response, "Multibet #1")
        self.assertContains(response, "Place on 22Bet")
        self.assertContains(response, "Place on Mozzart")

    def test_retired_and_unknown_tabs_fall_back_to_banker_for_the_public(self):
        for tab in ("mega", "gg", "mix", "nonsense"):
            response = self.client.get(reverse("accumulator"), {"tab": tab})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["active_tab"], "banker", tab)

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
        self.assertRegex(html, r"(Moderate|High|Very high) risk")
        self.assertIn("Fair odds", html)
        self.assertIn("Play it only if your bookmaker pays", html)
        self.assertIn("Weakest leg:", html)
        # no results leak to the public page
        self.assertNotIn("result-badge", html)


class TierRulesTests(TestCase):
    """Standard and Long shot need legs from more than one league (two per
    league at most), so this slate spreads 90 matches across 9 leagues."""

    def setUp(self):
        rng = random.Random(11)
        today = timezone.localtime().date()
        day_start = timezone.make_aware(datetime.combine(today, datetime.min.time()))
        leagues = [League.objects.create(name=f"League {k}", country="X") for k in range(9)]
        for i in range(90):
            league = leagues[i % 9]
            home = Team.objects.create(name=f"Home {i}", short_name=f"H{i:02d}", league=league)
            away = Team.objects.create(name=f"Away {i}", short_name=f"A{i:02d}", league=league)
            match = Match.objects.create(
                league=league, home_team=home, away_team=away, status="scheduled",
                kickoff=day_start + timedelta(hours=1, minutes=i % 23),
            )
            markets = {
                "over_under": {"prob_over_15": rng.uniform(70, 94), "prob_over_25": rng.uniform(40, 70),
                               "prob_over_35": rng.uniform(15, 40)},
                "draw_no_bet": {"prob_home": rng.uniform(55, 92)},
                "btts": {"prob_yes": rng.uniform(35, 70)},
            }
            Prediction.objects.create(match=match, source="bzzoiro", tip_type="free",
                                      prediction="Home Win", odds=decimal.Decimal("1.50"),
                                      confidence=70, markets=markets)

    def _slips(self, tab):
        return self.client.get(reverse("accumulator"), {"tab": tab}).context["multibets"]

    def test_tier_sizes_floors_return_window_and_independence(self):
        spec = {"banker": ((2,), 72, (1.5, 2.3), 3), "standard": ((3, 4), 68, (2.3, 4.5), 3),
                "longshot": ((4, 5), 65, (4.5, 9.0), 2)}
        for tab, (sizes, floor, (lo, hi), max_slips) in spec.items():
            slips = self._slips(tab)
            self.assertTrue(1 <= len(slips) <= max_slips, f"{tab}: {len(slips)} slips")
            used = set()
            for mb in slips:
                self.assertIn(len(mb["legs"]), sizes, tab)
                ids = {leg["match_id"] for leg in mb["legs"]}
                self.assertEqual(len(ids), len(mb["legs"]))
                self.assertFalse(used & ids, f"{tab}: a match is reused across slips")
                used |= ids
                self.assertTrue(all(leg["probability"] >= floor for leg in mb["legs"]), tab)
                self.assertTrue(all(leg["market_type"] != "double_chance" for leg in mb["legs"]), tab)
                fair = mb["price"]["fair_odds"]
                self.assertTrue(lo - 0.03 <= fair <= hi + 0.03, f"{tab}: fair odds {fair} outside {lo}-{hi}")
                per_league = {}
                for leg in mb["legs"]:
                    lg = Match.objects.get(pk=leg["match_id"]).league_id
                    per_league[lg] = per_league.get(lg, 0) + 1
                self.assertLessEqual(max(per_league.values()), 2, f"{tab}: >2 legs from one league")

    def test_risk_gets_blunter_as_legs_grow(self):
        banker = self._slips("banker")[0]["risk"]["css"]
        longshot = self._slips("longshot")[0]["risk"]["css"]
        order = ["medium", "high", "very-high"]
        self.assertLessEqual(order.index(banker), order.index(longshot))
