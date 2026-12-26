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
    def picks(self, days=0):
        return money.picks_for(timezone.localdate() + timedelta(days=days))

    def test_likeliest_first_and_at_most_three(self):
        for chance, price in ((66, 1.52), (70, 1.43), (68, 1.47), (73, 1.37)):
            self.match(chance, price)
        self.assertEqual([r["chance"] for r in self.picks()], [73, 70, 68])

    def test_unlikely_or_doubtful_bets_are_never_picked(self):
        self.match(50, 2.40)       # half of these lose, however well they pay
        self.match(64, 1.56)       # just under the floor
        self.match(75, 1.55)       # bookmakers say 65%, we say 75%: missing news, not a gift
        self.match(80, 1.22)       # pays too little for the risk
        self.match(70, None)       # no bookmaker price
        self.assertEqual(self.picks(), [])
        page = self.client.get("/")
        self.assertIsNone(page.context["day_pick"])
        self.assertEqual(self.client.get("/football-tips/money-picks/").status_code, 200)

    def test_under_15_goals_is_not_picked_when_unlikely(self):
        m = self.match(40, None)
        Match.objects.filter(pk=m.pk).update(market_odds={"odds": {"under_15_goals": 3.40, "over_15_goals": 1.36}})
        Prediction.objects.filter(match=m).update(markets={"over_under": {"prob_over_15": 73}}, confidence=73)
        self.assertEqual([r["label"] for r in self.picks()], ["Over 1.5 Goals"])

    def test_pick_below_the_tax_line_says_so(self):
        m = self.match(70, 1.43)
        self.assertFalse(self.picks()[0]["beats_tax"])
        self.assertContains(self.client.get(m.get_absolute_url()), "Below tax line")

    def test_saved_picks_do_not_change_when_prices_move(self):
        m = self.match(70, 1.43)
        money.save_today()
        Match.objects.filter(pk=m.pk).update(market_odds={"odds": {"home_win": 1.90}})
        cache.clear()
        money.save_today()
        self.assertEqual(float(MoneyPick.objects.get().odds), 1.43)

    def test_free_places_are_filled_later_but_never_beyond_three(self):
        self.match(70, 1.43)
        money.save_today()
        for _ in range(4):
            self.match(72, 1.39)
        money.save_today()
        money.save_today()
        self.assertEqual([r["chance"] for r in self.picks()], [70, 72, 72])

    def test_future_days_are_a_preview_and_not_saved(self):
        self.match(70, 1.43, hours=24)
        self.assertEqual(len(self.picks(1)), 1)
        self.assertFalse(MoneyPick.objects.exists())

    def test_match_page_and_home_card_carry_the_pick(self):
        m = self.match(70, 1.43)
        money.save_today()
        self.assertContains(self.client.get("/"), "Pick of the day")
        page = self.client.get(m.get_absolute_url())
        self.assertContains(page, "Best pick")
        self.assertEqual(page.context["board"]["result"][0]["pct"], 70)


class OnePriceTests(MoneyBase):
    def test_old_money_links_go_to_the_front_page(self):
        self.assertRedirects(self.client.get("/money/"), "/")
        self.assertEqual(self.client.get("/money/?day=tomorrow")["Location"], "/football-tips/tomorrow/")

    def test_price_change_before_kickoff_is_shown_and_flagged(self):
        m = self.match(70, 1.43)
        money.save_today()
        for price, good in ((1.60, True), (1.35, False)):
            Match.objects.filter(pk=m.pk).update(market_odds={"odds": {"home_win": price}})
            row = money.picks_for(timezone.localdate())[0]
            self.assertEqual((row["odds"], row["beats_tax"]), (price, good))

    def test_the_card_uses_the_newest_price(self):
        m = self.match(65, 1.62, tip=("Home Win", "match_result", 65))
        self.assertContains(self.client.get("/"), ">1.62</b>")
        Match.objects.filter(pk=m.pk).update(market_odds={"odds": {"home_win": 1.58}})
        cache.clear()
        self.assertContains(self.client.get("/football-tips/1x2/"), ">1.58</b>")

    def test_tiny_odds_are_not_listed(self):
        m = self.match(62, 1.70, tip=("Over 1.5 Goals", "over_under", 88))
        Match.objects.filter(pk=m.pk).update(market_odds={"odds": {"home_win": 1.70, "over_15_goals": 1.05}})
        html = self.client.get("/").content.decode()
        self.assertNotIn(">1.05</b>", html)
        self.assertIn(">1.70</b>", html)               # the match stays, with a tip worth taking

    def test_an_old_unlikely_tip_goes_before_kickoff_but_stays_once_started(self):
        big = dict(big_label="Under 1.5 Goals", big_market_type="over_under", big_confidence=30, big_odds="3.30")
        soon, started = self.match(60, None), self.match(60, None, hours=-1, status="live", home_score=0, away_score=0)
        Prediction.objects.update(**big)
        self.assertNotContains(self.client.get(soon.get_absolute_url()), 'data-level="high"')
        self.assertContains(self.client.get(started.get_absolute_url()), 'data-level="high"')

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

    def test_it_is_never_a_best_pick_but_old_ones_are_marked_right(self):
        m = self.match(43, None)
        Match.objects.filter(pk=m.pk).update(market_odds={"odds": {"dnb_home": 1.45}})
        Prediction.objects.filter(match=m).update(markets={
            "match_result": {"prob_home": 43, "prob_draw": 28, "prob_away": 29}, "draw_no_bet": {"prob_home": 69}})
        self.assertEqual(money.picks_for(timezone.localdate()), [])
        MoneyPick.objects.create(match=m, day=timezone.localdate(), label=f"Draw No Bet: {m.home_team.name}",
                                 market_type="draw_no_bet", chance=60, odds="1.85")
        Match.objects.filter(pk=m.pk).update(market_odds={"odds": {"dnb_home": 1.85}})
        row = money.picks_for(timezone.localdate())[0]
        self.assertEqual((row["odds"], row["beats_tax"], row["lowest"]), (1.85, False, 1.92))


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
