import re
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from predictions import money
from predictions.models import League, Match, MoneyPick, Prediction, Team
from predictions.test_import_command import FakeResp, FakeSession
from predictions.test_utils import freeze_clock


class TaxTests(SimpleTestCase):

    def test_break_even_line(self):
        self.assertAlmostEqual(money.MIN_RETURN * money.KEEP, 1)


class MoneyBase(TestCase):
    def setUp(self):
        freeze_clock(self, hour=9)
        cache.clear()
        self.league = League.objects.create(name="Premier League", country="England")
        self.n = 0

    def match(self, home_pct, price, hours=5, tip=("Over 1.5 Goals", "over_under", 78), **kw):
        self.n += 1
        h, a = (Team.objects.create(name=f"{s}{self.n}", short_name=s, league=self.league) for s in ("Home", "Away"))
        kw.setdefault("status", "scheduled")
        m = Match.objects.create(league=self.league, home_team=h, away_team=a, external_id=str(self.n),
                                 kickoff=timezone.now() + timedelta(hours=hours),
                                 market_odds={"odds": {"home_win": price}} if price else None, **kw)
        rest = 100 - home_pct
        Prediction.objects.create(
            match=m, source="bzzoiro", prediction=tip[0], market_type=tip[1], odds="1.28", confidence=tip[2],
            markets={"match_result": {"prob_home": home_pct, "prob_draw": rest / 2, "prob_away": rest / 2}})
        return m


class MoneyPickTests(MoneyBase):
    def test_only_picks_that_beat_the_tax_and_at_most_three(self):
        good = [self.match(50, 2.40, hours=3 + i) for i in range(4)]      # 0.50 x 2.40 = 1.20
        self.match(50, 2.10)                                              # 1.05: below the tax line
        rows = money.picks_for(timezone.localdate())
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["beats_tax"] for r in rows))
        self.assertTrue({r["match"].pk for r in rows} <= {m.pk for m in good})

    def test_a_day_with_matches_is_never_empty(self):
        self.match(50, 2.05)
        rows = money.picks_for(timezone.localdate())
        self.assertEqual([r["beats_tax"] for r in rows], [False])
        m = Match.objects.get()
        self.assertContains(self.client.get(m.get_absolute_url()), "Below tax line")
        self.assertContains(self.client.get("/football-tips/money-picks/"), m.get_absolute_url())

    def test_no_bookmaker_price_still_gives_a_marked_pick(self):
        self.match(48, None)
        row = money.picks_for(timezone.localdate())[0]
        self.assertFalse(row["real"] or row["beats_tax"])

    def test_price_that_looks_too_good_is_ignored(self):
        self.match(55, 3.40)       # bookmakers say 29%, we say 55%: missing news, not a gift
        self.assertFalse(any(r["real"] and r["label"] == "Home Win" for r in money.picks_for(timezone.localdate())))

    def test_saved_picks_do_not_change_when_prices_move(self):
        m = self.match(50, 2.40)
        money.save_today()
        Match.objects.filter(pk=m.pk).update(market_odds={"odds": {"home_win": 1.50}})
        cache.clear()
        money.save_today()
        self.assertEqual(float(MoneyPick.objects.get().odds), 2.40)

    def test_a_better_pick_found_later_is_added(self):
        self.match(50, 2.05)
        money.save_today()
        self.match(50, 2.40)
        money.save_today()
        self.assertEqual(MoneyPick.objects.filter(beats_tax=True).count(), 1)
        self.assertEqual(MoneyPick.objects.count(), 2)

    def test_future_days_are_a_preview_and_not_saved(self):
        self.match(50, 2.40, hours=24)
        self.assertEqual(len(money.picks_for(timezone.localdate() + timedelta(days=1))), 1)
        self.assertFalse(MoneyPick.objects.exists())

    def test_match_page_and_home_card_carry_the_pick(self):
        m = self.match(50, 2.40)
        money.save_today()
        self.assertContains(self.client.get("/"), "Pick of the day")
        page = self.client.get(m.get_absolute_url())
        self.assertContains(page, "Money pick")
        self.assertEqual(page.context["board"]["result"][0]["pct"], 50)


class OnePriceTests(MoneyBase):
    def test_old_money_links_go_to_the_front_page(self):
        self.assertRedirects(self.client.get("/money/"), "/")
        self.assertEqual(self.client.get("/money/?day=tomorrow")["Location"], "/football-tips/tomorrow/")

    def test_price_drop_before_kickoff_is_shown_and_flagged(self):
        m = self.match(50, 2.40)
        money.save_today()
        Match.objects.filter(pk=m.pk).update(market_odds={"odds": {"home_win": 2.00}})
        row = money.picks_for(timezone.localdate())[0]
        self.assertEqual((row["odds"], row["beats_tax"]), (2.0, False))

    def test_the_card_uses_the_newest_price(self):
        for i in range(4):
            self.match(50, 2.40 + i / 10, hours=3 + i)
        m = self.match(50, 2.05, hours=8)
        Prediction.objects.filter(match=m).update(big_label="Home Win", big_market_type="match_result",
                                                  big_confidence=50, big_odds="1.90", big_real=True)
        self.assertContains(self.client.get("/"), ">2.05</b>")

    def test_tiny_odds_are_not_listed(self):
        for i in range(3):
            self.match(50, 2.40 + i / 10, hours=3 + i)
        m = self.match(50, 2.05, hours=8, tip=("Over 1.5 Goals", "over_under", 88))
        Match.objects.filter(pk=m.pk).update(market_odds={"odds": {"home_win": 2.05, "over_15_goals": 1.05}})
        html = self.client.get("/").content.decode()
        self.assertNotIn(">1.05</b>", html)
        self.assertIn(m.get_absolute_url(), html)      # the match stays, with a tip worth taking

    def test_lowest_odds_worth_taking(self):
        self.assertEqual(money.lowest_odds(50), 2.22)
        self.assertTrue(money.beats_tax(50, money.lowest_odds(50)))
        self.assertFalse(money.beats_tax(50, 2.21))


class DrawNoBetTests(MoneyBase):
    """A draw hands the stake back, so it must not count as a win."""

    def test_the_draw_lowers_the_return(self):
        self.assertTrue(money.beats_tax(60, 1.85))                 # 1.11 if a draw were impossible
        self.assertFalse(money.beats_tax(60, 1.85, draw=28))       # 0.72 x 1.11 + 0.28 = 1.079
        self.assertFalse(money.beats_tax(60, 3.00, draw=None))     # draw unknown: claim nothing
        lowest = money.lowest_odds(60, 28)
        self.assertEqual(lowest, 1.92)
        self.assertTrue(money.beats_tax(60, lowest, draw=28))
        self.assertFalse(money.beats_tax(60, lowest - 0.01, draw=28))

    def test_site_marks_it_below_the_tax_line(self):
        m = self.match(43, None)
        Match.objects.filter(pk=m.pk).update(market_odds={"odds": {"dnb_home": 1.85}})
        Prediction.objects.filter(match=m).update(markets={
            "match_result": {"prob_home": 43, "prob_draw": 28, "prob_away": 29}, "draw_no_bet": {"prob_home": 60}})
        for _ in range(2):                                          # chosen, then read back
            row = money.picks_for(timezone.localdate())[0]
            self.assertEqual((row["market_type"], row["real"], row["beats_tax"], row["lowest"]),
                             ("draw_no_bet", True, False, 1.92))
        self.assertContains(self.client.get("/"), "Below tax line")


class NoStatisticsTests(MoneyBase):
    def test_win_record_is_gone_everywhere(self):
        self.match(50, 2.40, hours=-20, status="finished", home_score=1, away_score=0)
        for url in ("/results/", "/predictions/"):
            self.assertRedirects(self.client.get(url), "/")
        for url in ("/", "/accumulator/", "/how-it-works/", "/football-tips/tomorrow/"):
            html = self.client.get(url).content.decode()
            self.assertNotRegex(html, r"KSh|pays \d")          # no money amounts or profit
            self.assertIsNone(re.search(r"tips won|hit rate|public record|graded in public|/results/", html, re.I), url)


@override_settings(BZZOIRO_API_KEY="k")
class EveryFixtureTests(MoneyBase):
    def run_import(self, events):
        class Resp(FakeResp):
            def json(resp):
                return {"results": events, "next": None}

        class Session(FakeSession):
            def get(s, url, params=None, timeout=None):
                return Resp() if url.endswith("/events/") else FakeResp()

        out = StringIO()
        with mock.patch("requests.Session", Session):
            call_command("import_bzzoiro", stdout=out, stderr=StringIO())
        return out.getvalue()

    def event(self, eid=900, **kw):
        base = {"id": eid, "league_id": 7, "league_name": "Kenya Premier League", "home_team_id": 71, "home_team": "Gor Mahia",
                "away_team_id": 72, "away_team": "AFC Leopards", "status": "upcoming",
                "event_date": (timezone.now() + timedelta(hours=4)).isoformat()}
        return dict(base, **kw)

    def test_match_without_a_forecast_is_added_and_listed(self):
        self.run_import([self.event()])
        Match.objects.filter(external_id="900").update(
            market_odds={"odds": {"home_win": 2.1, "draw": 3.0, "away_win": 3.6}})
        html = self.client.get("/").content.decode()
        self.assertIn("Gor Mahia", html)
        self.assertIn("<b>2.10</b>", html)

    def test_nested_fields_and_moved_kickoff(self):
        nested = self.event(league={"id": 7, "name": "KPL"}, home_team={"id": 71, "name": "Gor Mahia"},
                            away_team={"id": 72, "name": "AFC Leopards"})
        self.run_import([nested])
        later = timezone.now() + timedelta(hours=6)
        self.run_import([dict(nested, event_date=later.isoformat())])
        self.assertEqual(Match.objects.get(external_id="900").kickoff, later)

    def test_unreadable_fixture_does_not_break_the_import(self):
        out = self.run_import([{"id": 5, "status": "upcoming"}, self.event()])
        self.assertIn("1 added, 1 unreadable", out)
