"""Quota-aware API use, /odds/ sweeps, real quotes and closing prices, tip
holds and the permanent calibration totals."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from predictions.test_utils import freeze_clock
from predictions import bzz_api, live_service, pick_backtest, pick_holds
from predictions import market_data as md
from predictions import pick_engine as pe
from predictions.models import CalibrationCell, League, Match, Prediction, Team


class FakeResp:
    def __init__(self, payload, status=200, headers=None):
        self._payload, self.status_code, self.headers = payload, status, headers or {}
        self.content = b"x"

    def json(self):
        return self._payload


def odds_row(event, market, outcome, price, **kw):
    return dict({"event_id": event, "market": market, "outcome": outcome, "decimal_odds": price,
                 "opening_decimal_odds": kw.pop("opening", price), "movement": kw.pop("movement", ""),
                 "closing_decimal_odds": kw.pop("closing", None), "bookmaker_count": kw.pop("books", 12),
                 "line": kw.pop("line", None)}, **kw)


class QuotaTests(SimpleTestCase):
    def setUp(self):
        cache.delete(bzz_api.QUOTA_KEY)

    def test_header_recorded_and_thresholds(self):
        self.assertTrue(bzz_api.allow("extra"))  # unknown -> allowed
        bzz_api._record(FakeResp({}, headers={"RateLimit": '"football";r=1200;t=5000'}))
        self.assertEqual(bzz_api.remaining(), 1200)
        self.assertTrue(bzz_api.allow("core"))
        self.assertTrue(bzz_api.allow("live"))
        self.assertFalse(bzz_api.allow("odds"))
        self.assertFalse(bzz_api.allow("extra"))

    def test_exhausted_quota_stops_everything(self):
        bzz_api._record(FakeResp({"code": "taster_exhausted"}, status=429, headers={"Retry-After": "900"}))
        self.assertEqual(bzz_api.remaining(), 0)
        self.assertFalse(bzz_api.allow("core"))

    def test_burst_limit_429_is_not_a_spent_quota(self):
        bzz_api._record(FakeResp({"code": "rate_limited"}, status=429, headers={"Retry-After": "1"}))
        self.assertIsNone(bzz_api.remaining())


class RowKeyTests(SimpleTestCase):
    def test_keys(self):
        k = lambda m, o, **kw: md.row_key(dict({"market": m, "outcome": o}, **kw))
        self.assertEqual(k("1x2", "HOME"), "home_win")
        self.assertEqual(k("over_under_25", "under"), "under_25_goals")
        self.assertEqual(k("double_chance", "X2"), "dc_x2")
        self.assertEqual(k("draw_no_bet", "AWAY"), "dnb_away")
        self.assertEqual(k("total_corners", "over", line=9.5), "corners_over_95")
        self.assertIsNone(k("total_corners", "over", line=7.5))
        self.assertIsNone(k("over_under_05", "over"))
        self.assertIsNone(k("asian_handicap", "HOME", line=-0.5))


class PricingTests(SimpleTestCase):
    BLOB = {"odds": {"home_win": 2.0, "draw": 3.5, "away_win": 4.0, "dc_1x": 1.25,
                     "over_25_goals": 1.9, "under_25_goals": 1.9},
            "close": {"over_25_goals": 1.8}}

    def test_real_quote_beats_derived(self):
        self.assertEqual(md.price_for_pick(self.BLOB, "double_chance", "Double Chance: A or Draw", "A", "B"), 1.25)
        # no dc_12 quote -> derived from 1X2: 1/(1/2 + 1/4) = 1.33
        self.assertEqual(md.price_for_pick(self.BLOB, "double_chance", "Double Chance: A or B", "A", "B"), 1.33)

    def test_closing_price(self):
        self.assertEqual(md.price_for_pick(self.BLOB, "over_under", "Over 2.5 Goals", "A", "B", part="close"), 1.8)
        # no official close -> last pre-match price
        self.assertEqual(md.price_for_pick(self.BLOB, "match_result", "Home Win", "A", "B", part="close"), 2.0)

    def test_fair_probability_removes_margin(self):
        self.assertAlmostEqual(md.fair_probability(self.BLOB, "over_25_goals"), 50.0)
        h = md.fair_probability(self.BLOB, "home_win")
        d = md.fair_probability(self.BLOB, "draw")
        a = md.fair_probability(self.BLOB, "away_win")
        self.assertAlmostEqual(h + d + a, 100.0)
        self.assertAlmostEqual(md.fair_probability(self.BLOB, "dc_1x"), h + d)
        self.assertIsNone(md.fair_probability(self.BLOB, "btts_yes"))


class _Data(TestCase):
    def setUp(self):
        cache.clear()
        self.league = League.objects.create(name="L", country="X", external_id="L1")
        self.home = Team.objects.create(name="Alpha", short_name="ALP", league=self.league, external_id="T1")
        self.away = Team.objects.create(name="Beta", short_name="BET", league=self.league, external_id="T2")
        self.n = 0

    def match(self, hours, **kw):
        self.n += 1
        kw.setdefault("status", "scheduled")
        return Match.objects.create(league=self.league, home_team=self.home, away_team=self.away,
                                    kickoff=timezone.now() + timedelta(hours=hours),
                                    external_id=str(100 + self.n), **kw)

    def pick(self, match, label="Over 2.5 Goals", market_type="over_under", confidence=75, **kw):
        kw.setdefault("markets", {"over_under": {"prob_over_25": confidence, "prob_under_25": 100 - confidence}})
        return Prediction.all_objects.create(match=match, source="bzzoiro", prediction=label,
                                             market_type=market_type, odds=Decimal("1.5"),
                                             confidence=confidence, **kw)


class SweepTests(_Data):
    def test_apply_rows_before_and_after_kickoff(self):
        upcoming, started = self.match(5), self.match(-1)
        rows = [
            odds_row(upcoming.external_id, "over_under_25", "over", 1.9, opening=2.1, movement="SHORTENING", books=9),
            odds_row(upcoming.external_id, "double_chance", "1X", 1.3),
            odds_row(started.external_id, "1x2", "HOME", 1.2, closing=1.5),   # in-play price ignored
            odds_row("999999", "1x2", "HOME", 2.0),                             # not one of ours
        ]
        ids = md.apply_odds_rows(rows)
        self.assertEqual(sorted(ids), sorted([upcoming.id, started.id]))
        upcoming.refresh_from_db()
        started.refresh_from_db()
        b = upcoming.market_odds
        self.assertEqual((b["odds"]["over_25_goals"], b["open"]["over_25_goals"],
                          b["move"]["over_25_goals"], b["books"]["over_25_goals"]), (1.9, 2.1, "SHORTENING", 9))
        self.assertEqual(b["odds"]["dc_1x"], 1.3)
        self.assertNotIn("home_win", started.market_odds["odds"])
        self.assertEqual(started.market_odds["close"]["home_win"], 1.5)

    def test_sweep_walks_each_market_with_cursor_and_remembers_start(self):
        m = self.match(5)
        calls = []

        class S:
            def get(self, url, params=None, timeout=None):
                calls.append((url, dict(params or {})))
                if params and params.get("market") == "1x2":
                    return FakeResp({"results": [odds_row(m.external_id, "1x2", "HOME", 2.0)],
                                     "next": "https://x/odds/?cursor=abc"})
                return FakeResp({"results": [], "next": None})

        ids, complete = md.sweep_odds(S(), budget_seconds=10)
        self.assertTrue(complete)
        self.assertEqual(ids, [m.id])
        first = [p for _u, p in calls if p]
        # first (full) walk: every market but corners; later walks: all of them
        self.assertEqual({p["market"] for p in first}, set(md.SWEEP_MARKETS) - {"total_corners"})
        self.assertTrue(all(p["cursor"] == "" and "updated_after" not in p for p in first))
        self.assertIn(("https://x/odds/?cursor=abc", {}), calls)
        since = cache.get(md.SWEEP_KEY)
        self.assertTrue(since)

        calls.clear()
        md.sweep_odds(S(), budget_seconds=10)
        later = [p for _u, p in calls if p]
        self.assertTrue(all(p.get("updated_after") == since for p in later))
        self.assertIn("total_corners", {p["market"] for p in later})

    def test_incomplete_full_walk_still_moves_on_to_changes_only(self):
        class Failing:
            def get(self, *a, **k):
                return FakeResp({}, status=500)

        md.sweep_odds(Failing(), budget_seconds=5)
        self.assertTrue(cache.get(md.SWEEP_KEY))

    def test_incomplete_sweep_keeps_old_since(self):
        cache.set(md.SWEEP_KEY, "2026-01-01T00:00:00Z")

        class Failing:
            def get(self, *a, **k):
                return FakeResp({}, status=500)

        _ids, complete = md.sweep_odds(Failing(), budget_seconds=5)
        self.assertFalse(complete)
        self.assertEqual(cache.get(md.SWEEP_KEY), "2026-01-01T00:00:00Z")


@override_settings(TIP_HOLDS=True)
class HoldTests(_Data):
    def setUp(self):
        super().setUp()
        freeze_clock(self)

    def blob(self, over=1.9, under=1.9, books=12, opening=None):
        return {"odds": {"over_25_goals": over, "under_25_goals": under},
                "books": {"over_25_goals": books}, "open": {"over_25_goals": opening or over}}

    def test_reasons(self):
        ok = self.pick(self.match(5, market_odds=self.blob(1.45, 2.8)), confidence=66)
        self.assertEqual(pick_holds.hold_reasons(ok), [])
        low = self.pick(self.match(5), confidence=55)
        self.assertIn("low", pick_holds.hold_reasons(low))
        thin = self.pick(self.match(5, market_odds=self.blob(1.45, 2.8, books=3)), confidence=66)
        self.assertIn("thin", pick_holds.hold_reasons(thin))
        drift = self.pick(self.match(5, market_odds=self.blob(1.6, 2.4)), confidence=62,
                          pick_price=Decimal("1.45"), pick_price_label="Over 2.5 Goals")
        self.assertIn("drift", pick_holds.hold_reasons(drift))
        # model says 80%, market (margin removed) says 50%
        disagree = self.pick(self.match(5, market_odds=self.blob(1.9, 1.9)), confidence=80)
        self.assertIn("disagree", pick_holds.hold_reasons(disagree))

    def test_held_tip_hidden_everywhere_and_released_when_price_recovers(self):
        m = self.match(30, market_odds=self.blob(1.9, 1.9))   # before match day
        p = self.pick(m, confidence=80)
        self.assertEqual(pick_holds.evaluate_holds(), (1, 0))
        self.assertFalse(Prediction.objects.filter(pk=p.pk).exists())
        self.assertEqual(m.predictions.count(), 0)
        self.assertTrue(Prediction.all_objects.get(pk=p.pk).withheld)

        m.market_odds = self.blob(1.3, 3.6)
        m.save()
        self.assertEqual(pick_holds.evaluate_holds(), (0, 1))
        self.assertTrue(Prediction.objects.filter(pk=p.pk).exists())

    def test_published_tip_stays_on_match_day_when_price_moves(self):
        m = self.match(5, market_odds=self.blob(1.3, 3.6))
        p = self.pick(m, confidence=80)
        self.assertEqual(pick_holds.evaluate_holds(), (0, 1))
        m.market_odds = self.blob(1.9, 1.9)   # would now be held as "disagree"
        m.save()
        self.assertEqual(pick_holds.evaluate_holds(), (0, 1))
        self.assertTrue(Prediction.objects.filter(pk=p.pk).exists())

    def test_held_tip_is_not_released_on_match_day(self):
        m = self.match(5, market_odds=self.blob(1.9, 1.9))
        p = self.pick(m, confidence=80)
        self.assertEqual(pick_holds.evaluate_holds(), (1, 0))
        m.market_odds = self.blob(1.3, 3.6)
        m.save()
        self.assertEqual(pick_holds.evaluate_holds(), (1, 0))
        self.assertFalse(Prediction.objects.filter(pk=p.pk).exists())

    def test_late_match_is_added_without_touching_the_others(self):
        self.pick(self.match(5), confidence=66)
        pick_holds.evaluate_holds()
        late = self.pick(self.match(6), confidence=66)
        self.assertEqual(pick_holds.evaluate_holds(), (0, 2))
        self.assertIsNotNone(Prediction.all_objects.get(pk=late.pk).locked_at)

    def test_list_is_decided_again_each_day(self):
        m = self.match(30, market_odds=self.blob(1.3, 3.6))
        p = self.pick(m, confidence=80)
        pick_holds.evaluate_holds()
        self.assertIsNone(Prediction.all_objects.get(pk=p.pk).locked_at)

    def test_decision_frozen_after_kickoff(self):
        m = self.match(-1, market_odds=self.blob(1.9, 1.9))
        p = self.pick(m, confidence=80)
        pick_holds.evaluate_holds()
        self.assertFalse(Prediction.all_objects.get(pk=p.pk).withheld)

    @override_settings(TIP_HOLDS=False)
    def test_switch_off(self):
        self.pick(self.match(5), confidence=40)
        self.assertEqual(pick_holds.evaluate_holds(), (0, 1))

    def test_held_tips_reported_separately(self):
        won = self.match(-30, status="finished", home_score=2, away_score=1, market_odds=self.blob(1.9, 1.9))
        held = self.match(-30, status="finished", home_score=0, away_score=0, market_odds=self.blob(1.9, 1.9))
        self.pick(won)
        self.pick(held, withheld=True, withheld_reason="thin,drift")
        text = "\n".join(pick_backtest.roi_report(30))
        self.assertRegex(text, r"ALL\s+picks\s+1\s+priced\s+1\s+hit\s+100\.0%")
        self.assertIn("HELD BACK", text)
        self.assertRegex(text, r"held: thin\s+picks\s+1")
        self.assertRegex(text, r"held: drift\s+picks\s+1")


class CalibrationCellTests(_Data):
    def test_fold_once_and_keep_after_matches_are_deleted(self):
        markets = {"over_under": {"prob_over_15": 85, "prob_under_15": 15}}
        for hs in (2, 0, 3):
            self.pick(self.match(-30, status="finished", home_score=hs, away_score=1), markets=markets)
        self.assertEqual(pe.fold_finished(), 3)
        self.assertEqual(pe.fold_finished(), 0)  # never counted twice
        cell = CalibrationCell.objects.get(cls="ou:over_1.5", league_key="", bin=8)
        self.assertEqual((cell.n, cell.hits), (3, 2))  # 3-1, 1-1 over 1.5; 0-1 not
        self.assertEqual(CalibrationCell.objects.get(cls="ou:over_1.5", league_key=str(self.league.id), bin=8).n, 3)

        Match.objects.all().delete()
        stats = pe.load_stats(force=True)
        self.assertEqual(stats["ou:over_1.5"]["bins"][8], [3, 2])
        self.assertEqual(stats["ou:over_1.5"]["lg"][str(self.league.id)][8], [3, 2])

    def test_unsettled_matches_wait(self):
        self.pick(self.match(-1, status="finished", home_score=1, away_score=0))
        self.assertEqual(pe.fold_finished(), 0)


class LiveUsageTests(_Data):
    def test_recent_events_list_only_every_ten_minutes(self):
        session = mock.Mock()
        with mock.patch.object(md, "fetch_live_events", return_value={}), \
                mock.patch.object(md, "fetch_recent_events", return_value=[]) as recent:
            live_service.refresh_scores(session)
            live_service.refresh_scores(session)
        self.assertEqual(recent.call_count, 1)

    def test_game_dropping_out_of_live_feed_fetches_final_score(self):
        self.match(-2, status="live")
        session = mock.Mock()
        with mock.patch.object(md, "fetch_live_events", return_value={}), \
                mock.patch.object(md, "fetch_recent_events", return_value=[]) as recent:
            live_service.refresh_scores(session)
            live_service.refresh_scores(session)
        self.assertEqual(recent.call_count, 2)

    @override_settings(BZZOIRO_API_KEY="k")
    def test_tick_runs_maintenance_at_most_every_half_hour(self):
        with mock.patch.object(md, "sync_odds", return_value=0) as sync:
            for _ in range(3):
                self.assertEqual(self.client.get("/api/tick/").status_code, 204)
        self.assertEqual(sync.call_count, 1)

    @override_settings(BZZOIRO_API_KEY="k")
    def test_low_quota_skips_odds_and_live(self):
        cache.set(bzz_api.QUOTA_KEY, {"r": 500})
        with mock.patch.object(md, "sync_odds") as sync:
            self.client.get("/api/tick/")
        sync.assert_not_called()
        self.assertFalse(live_service.refresh_if_due())
