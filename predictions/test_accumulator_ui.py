from django.test import SimpleTestCase

from predictions import multibet_service as mbs


class RiskProfileTests(SimpleTestCase):
    def test_labels_are_blunt_and_ordered(self):
        self.assertEqual(mbs.risk_profile(40, 5)["css"], "medium")
        self.assertEqual(mbs.risk_profile(28, 5)["css"], "high")
        self.assertEqual(mbs.risk_profile(15, 5)["css"], "very-high")

    def test_one_in_n(self):
        self.assertEqual(mbs.risk_profile(25, 6)["one_in"], 4)
        self.assertEqual(mbs.risk_profile(99, 2)["one_in"], 2)  # never "1 in 1"

    def test_many_legs_flag(self):
        self.assertTrue(mbs.risk_profile(20, 9)["many_legs"])
        self.assertFalse(mbs.risk_profile(20, 4)["many_legs"])

    def test_zero_probability_does_not_crash(self):
        self.assertIsNone(mbs.risk_profile(0, 3)["one_in"])

    def test_weakest_leg(self):
        legs = [{"probability": 80}, {"probability": 61}, {"probability": 90}]
        self.assertEqual(mbs.weakest_leg(legs)["probability"], 61)
        self.assertIsNone(mbs.weakest_leg([]))
