from django.test import SimpleTestCase

from predictions import multibet_service as mbs


class RiskProfileTests(SimpleTestCase):
    def test_labels_are_blunt_and_ordered(self):
        self.assertEqual(mbs.risk_profile(64, 2)["css"], "medium")
        self.assertEqual(mbs.risk_profile(40, 4)["css"], "high")
        self.assertEqual(mbs.risk_profile(15, 5)["css"], "very-high")

    def test_expected_wording(self):
        self.assertEqual(mbs.risk_profile(25, 6)["expected"], "about 1 in 4")
        self.assertEqual(mbs.risk_profile(87, 2)["expected"], "about 9 in 10")   # not "1 in 2"
        self.assertEqual(mbs.risk_profile(70, 2)["expected"], "about 7 in 10")
        self.assertEqual(mbs.risk_profile(99, 2)["expected"], "about 9 in 10")   # never "10 in 10"
        self.assertEqual(mbs.risk_profile(40, 4)["expected"], "about 4 in 10")   # not "1 in 2"

    def test_many_legs_flag(self):
        self.assertTrue(mbs.risk_profile(20, 9)["many_legs"])
        self.assertFalse(mbs.risk_profile(20, 4)["many_legs"])

    def test_zero_probability_does_not_crash(self):
        self.assertIsNone(mbs.risk_profile(0, 3)["expected"])

    def test_weakest_leg(self):
        legs = [{"probability": 80}, {"probability": 61}, {"probability": 90}]
        self.assertEqual(mbs.weakest_leg(legs)["probability"], 61)
        self.assertIsNone(mbs.weakest_leg([]))


class PriceInfoTests(SimpleTestCase):
    def test_fair_price_and_worth_playing_price_without_market_odds(self):
        legs = [{"odds_source": "model", "odds": 1.25}, {"odds_source": "model", "odds": 1.25}]
        info = mbs.price_info(legs, 64.0)
        self.assertEqual(info["basis"], "fair")
        self.assertAlmostEqual(info["fair_odds"], 1.56, places=2)
        self.assertAlmostEqual(info["worth_odds"], 1.64, places=2)   # 5% over fair
        self.assertEqual(info["headline"], info["fair_odds"])
        self.assertIsNone(info["edge"])

    def test_market_prices_give_a_real_edge(self):
        legs = [{"odds_source": "market", "odds": 1.30}, {"odds_source": "market", "odds": 1.30}]
        info = mbs.price_info(legs, 64.0)            # 0.64 * 1.69 = 1.0816
        self.assertEqual(info["basis"], "market")
        self.assertAlmostEqual(info["edge"], 8.2, places=1)
        self.assertEqual(info["headline"], 1.69)

    def test_one_model_priced_leg_means_fair_basis(self):
        legs = [{"odds_source": "market", "odds": 1.30}, {"odds_source": "model", "odds": 1.25}]
        self.assertEqual(mbs.price_info(legs, 64.0)["basis"], "fair")


class PriceSanityTests(SimpleTestCase):
    def test_unreachable_worth_price_is_flagged(self):
        # 1.03 x model 1.26 = 1.30 at the bookmakers, far below the 1.59 "play at" price
        legs = [{"odds_source": "market", "odds": 1.03, "probability": 83.0},
                {"odds_source": "model", "odds": 1.26, "probability": 80.0}]
        info = mbs.price_info(legs, 66.4)
        self.assertEqual(info["estimated_odds"], 1.30)
        self.assertFalse(info["reachable"])

    def test_reachable_when_bookmaker_pays_enough(self):
        legs = [{"odds_source": "market", "odds": 1.40, "probability": 78.0},
                {"odds_source": "model", "odds": 1.27, "probability": 79.0}]
        self.assertTrue(mbs.price_info(legs, 61.6)["reachable"])

    def test_wild_disagreement_never_claims_an_edge(self):
        # model 81%, bookmakers 3.36 (30%): a feed error, not a +180% edge
        legs = [{"odds_source": "market", "odds": 3.36, "probability": 81.0},
                {"odds_source": "market", "odds": 1.25, "probability": 83.0}]
        info = mbs.price_info(legs, 66.6)
        self.assertIsNone(info["edge"])
        self.assertEqual(info["basis"], "fair")

    def test_credible_price_helper(self):
        from predictions.market_picks import is_credible_price, is_value_pick
        self.assertTrue(is_credible_price(70, 1.50))
        self.assertFalse(is_credible_price(81, 3.36))
        self.assertTrue(is_credible_price(70, None))
        self.assertFalse(is_value_pick(81, 3.36))


class WomensLeagueTests(SimpleTestCase):
    def test_detects_womens_competitions(self):
        from predictions.models import League
        self.assertTrue(League(name="Frauen-Bundesliga").is_womens)
        self.assertTrue(League(name="Women's Super League").is_womens)
        self.assertFalse(League(name="2. Bundesliga").is_womens)


class TierBuilderTests(SimpleTestCase):
    def _opts(self, probs, market="over_under", bits=None):
        return [{"match_id": i, "market_type": market, "label": f"Over {i}.5 Goals",
                 "probability": p, "bits": (bits[i] if bits else 0.0), "league_id": 1 + (i % 4)}
                for i, p in enumerate(probs)]

    def test_near_certainties_are_refused_because_they_pay_nothing(self):
        from predictions.multibet_tiers import assemble_tier
        # two 93% legs: model price 1.16, below the 1.50 a banker must pay
        self.assertEqual(assemble_tier(self._opts([93, 93]), "banker"), [])

    def test_double_chance_is_never_used(self):
        from predictions.multibet_tiers import assemble_tier
        self.assertEqual(assemble_tier(self._opts([80, 80, 78, 78], market="double_chance"), "banker"), [])

    def test_banker_pairs_land_inside_the_return_window(self):
        from predictions.multibet_tiers import assemble_tier
        slips = assemble_tier(self._opts([80, 80, 76, 76]), "banker")
        self.assertEqual(len(slips), 2)
        for s in slips:
            self.assertEqual(len(s["legs"]), 2)
            fair = 100 / s["combined_probability"]
            self.assertTrue(1.5 <= fair <= 2.3, fair)

    def test_nothing_is_forced_from_weak_legs(self):
        from predictions.multibet_tiers import assemble_tier
        self.assertEqual(assemble_tier(self._opts([60, 60, 60, 60, 60, 60]), "standard"), [])

    def test_fair_odds_are_the_inverse_of_probability(self):
        from predictions.multibet_tiers import assemble_tier
        slip = assemble_tier(self._opts([80, 80]), "banker")[0]
        self.assertAlmostEqual(slip["combined_probability"], 64.0)
        self.assertAlmostEqual(slip["combined_odds"], 1.56, places=2)
        self.assertTrue(all(l["odds_source"] == "model" for l in slip["legs"]))

    def test_market_price_is_used_when_given(self):
        from predictions.multibet_tiers import assemble_tier
        opts = self._opts([80, 80])
        for o in opts:
            o["odds"], o["odds_source"] = 1.2, "market"
        slip = assemble_tier(opts, "banker")[0]
        self.assertEqual(slip["combined_odds"], 1.44)

    def test_information_beats_probability_inside_the_window(self):
        from predictions.multibet_tiers import assemble_tier
        # legs 0,1 are 80% but carry no information; legs 2,3 are 78% with high information
        opts = self._opts([80, 80, 78, 78], bits=[0.01, 0.01, 0.30, 0.30])
        slip = assemble_tier(opts, "banker")[0]
        self.assertEqual({l["match_id"] for l in slip["legs"]}, {2, 3})

    def test_same_match_never_twice_in_a_slip(self):
        from predictions.multibet_tiers import assemble_tier
        opts = self._opts([80, 78])
        opts.append(dict(opts[0], label="Under 3.5 Goals", probability=79))   # second option, match 0
        for s in assemble_tier(opts, "banker"):
            ids = [l["match_id"] for l in s["legs"]]
            self.assertEqual(len(ids), len(set(ids)))

    def test_league_cap_of_two(self):
        from predictions.multibet_tiers import assemble_tier
        opts = self._opts([76, 76, 76, 76])
        for o in opts:
            o["league_id"] = 7                 # every leg from one league
        for s in assemble_tier(opts, "standard"):
            self.assertLessEqual(len(s["legs"]), 2)


class DoubleChanceGradingTests(SimpleTestCase):
    def _pred(self, label):
        from types import SimpleNamespace
        match = SimpleNamespace(home_team="Mjällby AIF", away_team="Pafos FC")
        return SimpleNamespace(market_type="double_chance", prediction=label, match=match)

    def test_away_or_draw_wins_when_away_side_wins(self):
        from predictions.views import _grade_prediction
        self.assertTrue(_grade_prediction(self._pred("Double Chance: Pafos FC or Draw"), 0, 1)[1])
        self.assertTrue(_grade_prediction(self._pred("Double Chance: Pafos FC or Draw"), 1, 1)[1])
        self.assertFalse(_grade_prediction(self._pred("Double Chance: Pafos FC or Draw"), 2, 1)[1])

    def test_home_or_draw(self):
        from predictions.views import _grade_prediction
        self.assertTrue(_grade_prediction(self._pred("Double Chance: Mjällby AIF or Draw"), 2, 0)[1])
        self.assertFalse(_grade_prediction(self._pred("Double Chance: Mjällby AIF or Draw"), 0, 1)[1])
