from django.test import SimpleTestCase, TestCase
from django.template import Context, Template
from django.urls import reverse

from predictions import pick_engine as pe
from predictions.templatetags.predictions_extras import badge_code, odds2


def mk(over15=80, over25=55, home=50, draw=25, away=25, dnb_home=60, btts=50):
    return {
        "match_result": {"prob_home": home, "prob_draw": draw, "prob_away": away},
        "over_under": {"prob_over_15": over15, "prob_over_25": over25, "prob_over_35": 25,
                       "prob_under_15": 100 - over15, "prob_under_25": 100 - over25, "prob_under_35": 75},
        "btts": {"prob_yes": btts},
        "draw_no_bet": {"prob_home": dnb_home},
    }


class BadgeTests(SimpleTestCase):
    def test_lookalike_clubs_differ(self):
        self.assertNotEqual(badge_code("Dundee FC"), badge_code("Dundee United"))
        self.assertNotEqual(badge_code("SL Benfica B"), badge_code("Sporting CP B"))
        self.assertNotEqual(badge_code("Manchester United"), badge_code("Muğlaspor"))
        self.assertNotEqual(badge_code("Eintracht Frankfurt"), badge_code("Sporting Gijón"))

    def test_no_punctuation_or_digits_leak(self):
        for name in ("Serikspor A.Ş.", "VfL Bochum 1848", "1. FC Kaiserslautern", "Keçiörengücü"):
            code = badge_code(name)
            self.assertRegex(code, r"^[A-Z]{3}$", name)

    def test_empty_name(self):
        self.assertEqual(badge_code(""), "?")


class OddsFormatTests(SimpleTestCase):
    def test_two_decimals(self):
        self.assertEqual(odds2(1.1), "1.10")
        self.assertEqual(odds2(1.3), "1.30")
        self.assertEqual(odds2("1.29"), "1.29")
        self.assertEqual(odds2(None), "\u2014")


class GradeTests(SimpleTestCase):
    def test_classes_and_pushes(self):
        self.assertTrue(pe.grade_class("ou:over_1.5", 1, 1))
        self.assertFalse(pe.grade_class("ou:under_2.5", 2, 1))
        self.assertIsNone(pe.grade_class("dnb:home", 1, 1))
        self.assertTrue(pe.grade_class("dc:home_draw", 1, 1))
        self.assertFalse(pe.grade_class("btts:yes", 2, 0))


class CalibrationTests(SimpleTestCase):
    def test_sparse_bin_stays_near_stated(self):
        stats = {"ou:over_1.5": {"n": 5, "hits": 0, "bins": {8: [5, 0]}}}
        self.assertGreater(pe.calibrated(85, "ou:over_1.5", stats), 60)

    def test_dense_bin_moves_to_reality(self):
        stats = {"ou:over_1.5": {"n": 2000, "hits": 1400, "bins": {8: [2000, 1400]}}}
        self.assertLess(abs(pe.calibrated(85, "ou:over_1.5", stats) - 70.0), 1.5)

    def test_no_history_means_stated(self):
        self.assertEqual(pe.calibrated(77, "btts:yes", {}), 77.0)


class ChoiceTests(SimpleTestCase):
    def test_without_history_picks_most_probable(self):
        pick = pe.choose_pick(mk(over15=90), "Aa", "Bb", stats={})
        self.assertEqual(pick["label"], "Over 1.5 Goals")

    def test_information_beats_generic_safety(self):
        # Over 1.5 lands 80% of the time anywhere, so 86% says little.
        # A 90% DNB on a clear favourite, against a 55% everyday rate, says a lot.
        stats = {
            "ou:over_1.5": {"n": 500, "hits": 400, "bins": {8: [300, 258], 9: [50, 45]}},
            "dnb:home": {"n": 500, "hits": 275, "bins": {8: [60, 54], 9: [30, 27]}},
        }
        pick = pe.choose_pick(mk(over15=86, dnb_home=90, home=70, draw=20, away=10), "Aa", "Bb", stats)
        self.assertEqual(pick["market_type"], "draw_no_bet")
        self.assertIn("Aa", pick["label"])

    def test_floor_is_respected_when_something_clears_it(self):
        # A sub-floor selection with enormous information must not beat an
        # eligible one: the floor is applied before information.
        stats = {"1x2:draw": {"n": 500, "hits": 50, "bins": {5: [100, 100]}}}
        pick = pe.choose_pick(mk(over15=82, draw=55, home=25, away=20), "Aa", "Bb", stats, min_prob=60)
        self.assertGreaterEqual(pick["probability"], 60)

    def test_falls_back_to_best_available_below_floor(self):
        pick = pe.choose_pick(mk(over15=52, over25=50, dnb_home=51, home=34, draw=33, away=33, btts=50),
                              "Aa", "Bb", stats={}, min_prob=99)
        self.assertIsNotNone(pick)

    def test_build_stats_roundtrip(self):
        rows = [(mk(over15=85), "Aa", "Bb", 2, 1)] * 50 + [(mk(over15=85), "Aa", "Bb", 0, 1)] * 50
        stats = pe.build_stats(rows)
        s = stats["ou:over_1.5"]
        self.assertEqual((s["n"], s["hits"]), (100, 50))
        self.assertAlmostEqual(pe.everyday_rate("ou:over_1.5", stats), 50.0)


class HomeLayoutTests(TestCase):
    def test_banner_sits_below_record_strip(self):
        html = self.client.get(reverse("home")).content.decode()
        strip = html.find('class="record-strip')
        banner = html.find("aff-frame--sidebar")
        self.assertGreater(strip, 0)
        self.assertGreater(banner, strip)

    def test_banner_still_on_other_pages(self):
        html = self.client.get(reverse("results")).content.decode()
        self.assertIn("aff-strip", html)  # compact sponsor strip, below the results


class PickReportPageTests(TestCase):
    def test_hidden_from_the_public(self):
        self.assertEqual(self.client.get("/staff/pick-report/").status_code, 404)

    def test_hidden_from_non_staff(self):
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_user("u", password="x"))
        self.assertEqual(self.client.get("/staff/pick-report/").status_code, 404)

    def test_staff_get_plain_text_report(self):
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_user("boss", password="x", is_staff=True))
        r = self.client.get("/staff/pick-report/?days=30")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "text/plain; charset=utf-8")
        self.assertIn("need 100+", r.content.decode())   # empty test database
