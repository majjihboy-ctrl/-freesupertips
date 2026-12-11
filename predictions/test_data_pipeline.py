"""Intraday refresh, odds coverage, pick prices / profit report, per-league
calibration and the xG check."""
import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from predictions import market_data as md
from predictions import pick_backtest
from predictions import pick_engine as pe
from predictions.models import League, Match, Prediction, Team

ODDS = {"odds": {"home_win": 2.0, "draw": 3.5, "away_win": 4.0,
                 "over_25_goals": 1.9, "btts_yes": 1.8, "btts_no": 2.0},
        "fetched_at": "2026-01-01T00:00:00+00:00"}


class PriceForPickTests(SimpleTestCase):
    def test_direct_price(self):
        self.assertEqual(md.price_for_pick(ODDS, "over_under", "Over 2.5 Goals", "A", "B"), 1.9)
        self.assertEqual(md.price_for_pick(ODDS, "btts", "BTTS: No", "A", "B"), 2.0)

    def test_double_chance_derived_from_1x2(self):
        # 1 / (1/2.0 + 1/3.5) = 1.27
        self.assertEqual(md.price_for_pick(ODDS, "double_chance", "Double Chance: A or Draw", "A", "B"), 1.27)
        self.assertEqual(md.price_for_pick(ODDS, "double_chance", "Double Chance: A or B", "A", "B"), 1.33)

    def test_draw_no_bet_derived_from_1x2(self):
        # 2.0 * (1 - 1/3.5) = 1.43
        self.assertEqual(md.price_for_pick(ODDS, "draw_no_bet", "Draw No Bet: A", "A", "B"), 1.43)
        self.assertEqual(md.price_for_pick(ODDS, "draw_no_bet", "Draw No Bet: B", "A", "B"), 2.86)

    def test_unpriced(self):
        self.assertIsNone(md.price_for_pick(ODDS, "corners", "Corners Over 9.5", "A", "B"))
        self.assertIsNone(md.price_for_pick(None, "over_under", "Over 2.5 Goals", "A", "B"))


class EngineTests(SimpleTestCase):
    def test_btts_no_is_a_candidate(self):
        sel = {l: p for _t, l, p in pe.pick_selections({"btts": {"prob_yes": 30}}, "A", "B")}
        self.assertEqual(sel["BTTS: No"], 70.0)

    def test_league_shrinks_toward_global(self):
        stats = {"ou:over_1.5": {"n": 2000, "hits": 1400, "bins": {8: [2000, 1400]},
                                 "lg": {"7": {8: [400, 360]}, "9": {8: [3, 0]}}}}
        overall = pe.calibrated(85, "ou:over_1.5", stats)
        strong = pe.calibrated(85, "ou:over_1.5", stats, league=7)
        thin = pe.calibrated(85, "ou:over_1.5", stats, league=9)
        self.assertGreater(strong, overall + 10)       # lots of league history moves it
        self.assertLess(abs(thin - overall), 8)        # three games barely do
        self.assertEqual(pe.calibrated(85, "ou:over_1.5", stats, league=99), overall)

    def test_build_stats_keeps_league_bins(self):
        m = {"over_under": {"prob_over_15": 85, "prob_under_15": 15}}
        stats = pe.build_stats([(m, "A", "B", 2, 1, 5), (m, "A", "B", 0, 0, 5)])
        self.assertEqual(stats["ou:over_1.5"]["lg"]["5"][8], [2, 1])

    def test_xg_conflict(self):
        low = {"expected_goals": {"home": 0.9, "away": 0.8}}
        self.assertTrue(pe.xg_conflict("ou:over_2.5", low))
        self.assertTrue(pe.xg_conflict("btts:yes", low))
        self.assertFalse(pe.xg_conflict("ou:under_2.5", low))
        self.assertTrue(pe.xg_conflict("1x2:home", {"expected_goals": {"home": 0.8, "away": 1.5}}))
        self.assertFalse(pe.xg_conflict("ou:over_2.5", {}))

    def test_xg_check_moves_the_pick(self):
        markets = {
            "over_under": {"prob_over_25": 85, "prob_under_25": 15},
            "match_result": {"prob_home": 45, "prob_draw": 25, "prob_away": 30},
            "expected_goals": {"home": 1.0, "away": 0.6},   # 1.6 total: Over 2.5 contradicts it
        }
        self.assertEqual(pe.choose_pick(markets, "A", "B", {}, use_xg=False)["label"], "Over 2.5 Goals")
        self.assertEqual(pe.choose_pick(markets, "A", "B", {}, use_xg=True)["label"], "Double Chance: A or B")


class _Fixtures(TestCase):
    def setUp(self):
        self.league = League.objects.create(name="Test League", country="X", external_id="L1")
        self.home = Team.objects.create(name="Alpha", short_name="ALP", league=self.league, external_id="T1")
        self.away = Team.objects.create(name="Beta", short_name="BET", league=self.league, external_id="T2")
        self.n = 0

    def match(self, hours, **kw):
        self.n += 1
        kw.setdefault("status", "scheduled")
        return Match.objects.create(league=self.league, home_team=self.home, away_team=self.away,
                                    kickoff=timezone.now() + timedelta(hours=hours),
                                    external_id=f"E{self.n}", **kw)

    def pick(self, match, label="Over 2.5 Goals", market_type="over_under", **kw):
        return Prediction.objects.create(match=match, source="bzzoiro", prediction=label,
                                         market_type=market_type, odds=Decimal("1.5"),
                                         confidence=kw.pop("confidence", 70),
                                         markets=kw.pop("markets", {}), **kw)


class OddsQueueTests(_Fixtures):
    def test_unpriced_then_near_kickoff_then_stale_and_fresh_skipped(self):
        now = timezone.now()
        stamp = lambda mins: {"odds": {}, "fetched_at": (now - timedelta(minutes=mins)).isoformat()}
        far_stale = self.match(30, market_odds=stamp(600))
        near_stale = self.match(2, market_odds=stamp(120))
        fresh = self.match(1, market_odds=stamp(10))
        unpriced = self.match(40)
        for m in (far_stale, near_stale, fresh, unpriced):
            self.pick(m)
        queue = md.odds_queue(now)
        self.assertEqual(queue, [unpriced, near_stale, far_stale])

    def test_no_fixed_cap(self):
        for i in range(150):
            self.pick(self.match(1 + i * 0.2))
        self.assertEqual(len(md.odds_queue()), 150)


class PickPriceTests(_Fixtures):
    def test_stamped_and_restamped_when_pick_changes(self):
        m = self.match(5, market_odds=ODDS)
        p = self.pick(m)
        self.assertEqual(md.stamp_pick_prices(), 1)
        p.refresh_from_db()
        self.assertEqual((p.pick_price, p.pick_price_label), (Decimal("1.90"), "Over 2.5 Goals"))

        # A later odds move does not overwrite the price the pick was set at...
        m.market_odds = {"odds": dict(ODDS["odds"], over_25_goals=1.7)}
        m.save()
        md.stamp_pick_prices()
        p.refresh_from_db()
        self.assertEqual(p.pick_price, Decimal("1.90"))

        # ...but a changed pick gets the price of the new selection.
        p.prediction, p.market_type = "BTTS: Yes", "btts"
        p.save()
        md.stamp_pick_prices()
        p.refresh_from_db()
        self.assertEqual((p.pick_price, p.pick_price_label), (Decimal("1.80"), "BTTS: Yes"))


class RoiReportTests(_Fixtures):
    def test_profit_at_closing_price(self):
        won = self.match(-30, status="finished", home_score=2, away_score=1, market_odds=ODDS)
        lost = self.match(-30, status="finished", home_score=0, away_score=0, market_odds=ODDS)
        unpriced = self.match(-30, status="finished", home_score=3, away_score=0)
        self.pick(won, pick_price=Decimal("2.00"), pick_price_label="Over 2.5 Goals")
        self.pick(lost)
        self.pick(unpriced)
        text = "\n".join(pick_backtest.roi_report(30))
        # 2 priced picks: +0.9 and -1.0 -> -0.1u, ROI -5%
        self.assertRegex(text, r"ALL\s+picks\s+3\s+priced\s+2\s+hit\s+50\.0%\s+avg odds 1\.90\s+profit\s+-0\.1u\s+ROI\s+-5\.0%")
        self.assertIn("beat the close 100% of the time", text)

    def test_full_report_runs_with_history(self):
        markets = {"over_under": {"prob_over_15": 80, "prob_under_15": 20, "prob_over_25": 55},
                   "match_result": {"prob_home": 50, "prob_draw": 25, "prob_away": 25},
                   "btts": {"prob_yes": 55}, "expected_goals": {"home": 1.4, "away": 1.1}}
        for i in range(120):
            m = self.match(-24 * (1 + i % 60), status="finished", home_score=i % 3, away_score=i % 2)
            self.pick(m, markets=markets)
        text = "\n".join(pick_backtest.run_report(90))
        for part in ("PROFIT CHECK", "PICKER BACKTEST", "B    A + per-league", "C    B + xG check"):
            self.assertIn(part, text)


@override_settings(CRON_SECRET="s3cret")
class CronRefreshTests(TestCase):
    def test_needs_secret(self):
        self.assertEqual(self.client.get("/cron/refresh/").status_code, 401)

    def test_runs_quick_import_then_odds_only(self):
        with mock.patch("django.core.management.call_command") as call:
            resp = self.client.get("/cron/refresh/", HTTP_AUTHORIZATION="Bearer s3cret")
        self.assertEqual(resp.status_code, 200)
        (imp, imp_kw), (sync, sync_kw) = [(c.args[0], c.kwargs) for c in call.call_args_list]
        self.assertEqual(imp, "import_bzzoiro")
        self.assertEqual((imp_kw["days"], imp_kw["days_back"], imp_kw["results_days_back"]), (1, 0, 1))
        self.assertEqual(sync, "sync_market_data")
        self.assertTrue(sync_kw["skip_corners"])
        self.assertGreaterEqual(sync_kw["odds_budget"], 40)

    def test_schedule_is_daily_entries_only(self):
        crons = json.loads((Path(settings.BASE_DIR) / "vercel.json").read_text())["crons"]
        refresh = [c for c in crons if c["path"] == "/cron/refresh/"]
        self.assertGreaterEqual(len(refresh), 8)
        for c in crons:  # one fixed minute + hour each: valid on Vercel's free plan
            minute, hour, *rest = c["schedule"].split()
            self.assertTrue(minute.isdigit() and hour.isdigit(), c)
            self.assertEqual(rest, ["*", "*", "*"])
