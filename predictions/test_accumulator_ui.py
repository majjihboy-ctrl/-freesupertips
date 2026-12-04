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
        self.assertEqual(mbs.risk_profile(40, 4)["expected"], "about 1 in 2")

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


class TierBuilderTests(SimpleTestCase):
    def _opts(self, probs, league=1):
        return [{"match_id": i, "market_type": "over_under", "label": "Over 1.5 Goals",
                 "probability": p, "league_id": league + (i % 3)} for i, p in enumerate(probs)]

    def test_banker_needs_two_legs_at_80_plus(self):
        from predictions.multibet_tiers import assemble_tier
        self.assertEqual(assemble_tier(self._opts([85, 79, 78]), "banker"), [])
        slips = assemble_tier(self._opts([88, 86, 84, 82, 81, 60]), "banker")
        self.assertEqual(len(slips), 2)
        self.assertEqual([len(s["legs"]) for s in slips], [2, 2])

    def test_nothing_is_forced_from_weak_legs(self):
        from predictions.multibet_tiers import assemble_tier
        self.assertEqual(assemble_tier(self._opts([71, 71, 71, 71, 71, 71]), "standard"), [])

    def test_fair_odds_are_the_inverse_of_probability(self):
        from predictions.multibet_tiers import assemble_tier
        slip = assemble_tier(self._opts([80, 80]), "banker")[0]
        self.assertAlmostEqual(slip["combined_probability"], 64.0)
        self.assertAlmostEqual(slip["combined_odds"], 1.56, places=2)
        self.assertTrue(all(l["odds_source"] == "model" for l in slip["legs"]))

    def test_market_price_is_used_when_given(self):
        from predictions.multibet_tiers import assemble_tier
        opts = self._opts([85, 85])
        for o in opts:
            o["odds"], o["odds_source"] = 1.2, "market"
        slip = assemble_tier(opts, "banker")[0]
        self.assertEqual(slip["combined_odds"], 1.44)
