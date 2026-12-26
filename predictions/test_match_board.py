from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from predictions import match_board, pick_engine as pe
from predictions.models import League, Match, Prediction, Team

MARKETS = {
    "match_result": {"prob_home": 32, "prob_draw": 32, "prob_away": 37},
    "btts": {"prob_yes": 46},
    "over_under": {"prob_over_15": 64, "prob_over_25": 38, "prob_over_35": 19},
    "draw_no_bet": {"prob_home": 46},
    "corners": {"prob_over_85": 51},
}


def _tip(mt, label, conf):
    return {"market_type": mt, "label": label, "conf": conf}


def _result(board):
    return {r["side"]: r["pct"] for r in board["result"]}


class CoherentEngineTests(SimpleTestCase):
    def test_home_draw_away_add_up_to_100_after_calibration(self):
        # History says home teams stated at 30-39% really won 60% of the time.
        stats = {"1x2:home": {"n": 200, "hits": 120, "bins": {3: [200, 120]}, "lg": {}}}
        rows = [r for r in pe.calibrated_selections(MARKETS, "A", "B", stats) if r[0] == "match_result"]
        self.assertAlmostEqual(sum(r[3] for r in rows), 100, places=6)
        self.assertLess(rows[0][3], pe.calibrated(32, "1x2:home", stats))


class BoardTests(SimpleTestCase):
    def test_board_repeats_the_published_chances(self):
        tips = [_tip("over_under", "Under 2.5 Goals", 70), _tip("btts", "BTTS: No", 59),
                _tip("match_result", "Home Win", 40)]
        board = match_board.build(MARKETS, "A", "B", tips, {})
        result = _result(board)
        self.assertEqual(result["home"], 40)
        self.assertEqual(sum(result.values()), 100)
        groups = {g["group"]: g["rows"] for g in board["groups"]}
        self.assertEqual(groups["Goals"][1]["right_pct"], 70)
        self.assertEqual(groups["Both teams to score"][0]["right_pct"], 59)

    def test_double_chance_and_win_tips_fit_together(self):
        tips = [_tip("double_chance", "Double Chance: A or Draw", 86), _tip("match_result", "Home Win", 68)]
        self.assertEqual(_result(match_board.build(MARKETS, "A", "B", tips, {})), {"home": 68, "draw": 18, "away": 14})

    def test_draw_no_bet_tip_sets_the_ratio(self):
        r = _result(match_board.build(MARKETS, "A", "B", [_tip("draw_no_bet", "Draw No Bet: B", 66)], {}))
        self.assertAlmostEqual(r["away"] / (r["away"] + r["home"]), 0.66, delta=0.015)

    def test_higher_goal_lines_are_never_likelier(self):
        for tip in (_tip("over_under", "Over 2.5 Goals", 75), _tip("over_under", "Under 1.5 Goals", 65), None):
            board = match_board.build(MARKETS, "A", "B", [tip] if tip else [], {})
            overs = [r["left_pct"] for r in board["groups"][0]["rows"]]
            self.assertEqual(overs, sorted(overs, reverse=True), tip)

    def test_empty_markets(self):
        self.assertEqual(match_board.build({}, "A", "B", [], {}), {"result": [], "groups": []})


class MatchPageTests(TestCase):
    def test_match_page_shows_every_tip_on_the_card_and_a_bet_button(self):
        cache.clear()
        lg = League.objects.create(name="Botola Pro", country="Morocco")
        h, a = (Team.objects.create(name=n, short_name=n[:3], league=lg) for n in ("Raja", "Wydad"))
        m = Match.objects.create(league=lg, home_team=h, away_team=a, status="scheduled",
                                 kickoff=timezone.now() + timedelta(hours=2))
        Prediction.objects.create(match=m, source="bzzoiro", prediction="Under 2.5 Goals", market_type="over_under",
                                  odds=Decimal("1.43"), confidence=70, markets=MARKETS,
                                  alt_label="Home Win", alt_market_type="match_result", alt_confidence=60,
                                  alt_odds=Decimal("1.70"), alt_real=True)
        r = self.client.get(m.get_absolute_url())
        self.assertContains(r, 'class="mp-level mp-level-', count=2)
        self.assertContains(r, "Raja to win")
        self.assertContains(r, "Bet on Mozzart")
        self.assertEqual(_result(r.context["board"])["home"], 60)


class AssetVersionTests(TestCase):
    def test_styles_and_scripts_carry_a_version(self):
        html = self.client.get("/").content.decode()
        for name in ("site.css", "app.js", "matchpro.js"):
            self.assertRegex(html, r"predictions/%s\?v=[0-9a-f]{10}" % name.replace(".", r"\."))

    def test_service_worker_only_caches_versioned_static_files(self):
        js = self.client.get("/sw.js").content.decode()
        self.assertIn("searchParams.has('v')", js)
        self.assertNotIn("addAll", js)
