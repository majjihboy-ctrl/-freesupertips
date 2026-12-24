from django.test import SimpleTestCase

from predictions.multibet_big import assemble


def leg(i, chance, odds=None, **kw):
    o = {"match_id": i, "market_type": "match_result", "label": f"L{i}", "probability": chance, "kickoff": i}
    if odds:
        o.update(odds=odds, odds_source="market")
    return dict(o, **kw)


class BigMultibetTests(SimpleTestCase):
    def test_three_mid_prices_make_ten_plus(self):
        slip = assemble([leg(1, 47, 2.43), leg(2, 55, 2.24), leg(3, 40, 2.84)], "ten")[0]
        self.assertEqual(len(slip["legs"]), 3)
        self.assertAlmostEqual(slip["combined_odds"], 15.46, places=2)
        self.assertAlmostEqual(slip["combined_probability"], 10.34, places=2)

    def test_better_return_wins_inside_the_window(self):
        options = [leg(1, 50, 2.4), leg(2, 50, 2.4), leg(3, 50, 2.4), leg(4, 38, 2.4)]
        self.assertEqual({l["match_id"] for l in assemble(options, "ten")[0]["legs"]}, {1, 2, 3})

    def test_a_chance_far_above_the_bookmaker_is_not_trusted(self):
        slips = assemble([leg(1, 70, 3.4), leg(2, 50, 2.4), leg(3, 50, 2.4)], "ten")
        self.assertFalse(any(l["odds_source"] == "market" and l["match_id"] == 1 for s in slips for l in s["legs"]))

    def test_few_matches_use_longer_legs_and_no_prices_use_the_model(self):
        self.assertEqual(len(assemble([leg(1, 25, 4.0), leg(2, 33, 3.2)], "ten")), 1)
        slip = assemble([leg(i, 45) for i in range(4)], "ten")[0]
        self.assertTrue(all(l["odds_source"] == "model" for l in slip["legs"]))

    def test_one_match_cannot_make_a_multibet(self):
        self.assertEqual(assemble([leg(1, 20, 5.0)], "ten"), [])
