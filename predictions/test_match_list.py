from datetime import date

from django.test import SimpleTestCase

from predictions import match_list
from predictions.models import Match, Prediction
from predictions.test_money import MoneyBase

MARKETS = {
    "match_result": {"prob_home": 62, "prob_draw": 22, "prob_away": 16},
    "over_under": {"prob_over_15": 80, "prob_over_25": 58, "prob_over_35": 30},
    "btts": {"prob_yes": 40}, "draw_no_bet": {"prob_home": 78},
}


class MainTipTests(SimpleTestCase):
    def test_safest_tip_first_and_past_days_keep_their_tip(self):
        tips = [{"level": "high"}, {"level": "medium"}, {"level": "low"}]
        self.assertEqual(match_list.main_tip(tips, date(2026, 12, 27))["level"], "low")
        self.assertEqual(match_list.main_tip(tips, date(2026, 12, 26))["level"], "medium")
        self.assertEqual(match_list.main_tip(tips[:2], date(2027, 1, 5))["level"], "medium")
        self.assertIsNone(match_list.main_tip([], date(2027, 1, 5)))


class ListPageTests(MoneyBase):
    def add(self, **kw):
        m = self.match(50, 2.05, **kw)
        Prediction.objects.filter(match=m).update(markets=MARKETS)
        return m

    def row(self, url, m):
        page = self.client.get(url)
        rows = [r for g in page.context["groups"] for r in g["rows"] if r["match"].pk == m.pk]
        return rows[0] if rows else None

    def test_each_match_is_listed_once_with_one_tip(self):
        m = self.add()
        html = self.client.get("/").content.decode()
        self.assertEqual(html.count('class="ml-row"'), 1)
        self.assertEqual(html.count('class="ml-tip"'), 1)
        self.assertIn(m.get_absolute_url(), html)

    def test_every_bet_button_opens(self):
        self.add()
        for tab in self.client.get("/").context["market_tabs"]:
            self.assertEqual(self.client.get(tab["url"]).status_code, 200, tab)

    def test_draw_and_correct_score_are_gone_and_old_links_still_work(self):
        self.add()
        labels = [tab["label"] for tab in self.client.get("/").context["market_tabs"]]
        self.assertIn("Draw no bet", labels)
        self.assertFalse({"Draw", "Correct score"} & set(labels))
        for slug in ("draw", "correct-score"):
            self.assertRedirects(self.client.get(f"/football-tips/{slug}/"), "/", status_code=301)
            self.assertRedirects(self.client.get(f"/football-tips/tomorrow/{slug}/"), "/football-tips/tomorrow/",
                                 status_code=301)
            self.assertNotContains(self.client.get("/sitemap.xml"), f"/{slug}/")

    def test_bet_buttons_show_that_bet(self):
        m = self.add()
        self.assertEqual(self.row("/football-tips/1x2/", m)["tip"]["label"], "Home Win")
        self.assertEqual(self.row("/football-tips/over-2-5-goals/", m)["tip"]["label"], "Over 2.5 Goals")
        self.assertIn("Draw No Bet", self.row("/football-tips/draw-no-bet/", m)["tip"]["label"])

    def test_a_bet_that_is_not_likely_enough_is_not_listed(self):
        self.add()
        page = self.client.get("/football-tips/both-teams-to-score/")     # 40%
        self.assertEqual(page.context["match_count"], 0)
        self.assertContains(page, "No matches for this bet")

    def test_chance_is_the_one_on_the_match_page(self):
        m = self.add(tip=("Over 2.5 Goals", "over_under", 61))
        self.assertEqual(self.row("/football-tips/over-2-5-goals/", m)["tip"]["conf"], 61)

    def test_yesterday_keeps_scores_and_marks(self):
        m = self.add(hours=-20, status="finished", home_score=2, away_score=1)
        r = self.client.get("/football-tips/yesterday/")
        self.assertContains(r, "FT 2–1")
        self.assertContains(r, 'title="Won"')
        self.assertTrue(self.row("/football-tips/yesterday/over-2-5-goals/", m)["tip"]["hit"])

    def test_postponed_and_live_rows(self):
        self.add(hours=1, status="postponed")
        self.add(hours=-1, status="live", home_score=1, away_score=1)
        r = self.client.get("/")
        self.assertContains(r, "Postponed")
        self.assertContains(r, "LIVE 1–1")

    def test_pick_of_the_day_stays_the_same(self):
        self.match(70, 1.43, hours=6)
        first = self.client.get("/").context["day_pick"]["match"].pk
        self.match(74, 1.35, hours=3)
        from django.core.cache import cache
        cache.clear()
        self.assertEqual(self.client.get("/").context["day_pick"]["match"].pk, first)

    def test_pick_below_the_tax_line_is_marked_and_shows_its_chance(self):
        self.match(70, 1.43)                                    # 0.70 x 1.43 is under 1.108
        self.assertContains(self.client.get("/"), "70% chance")
        for url in ("/", "/football-tips/money-picks/"):
            self.assertContains(self.client.get(url), "Below tax line", count=1)

    def test_pick_that_beats_the_tax_has_no_warning(self):
        m = self.match(70, 1.43)
        self.client.get("/")                                    # saved, then the price rises
        Match.objects.filter(pk=m.pk).update(market_odds={"odds": {"home_win": 1.60}})
        for url in ("/", "/football-tips/money-picks/"):
            page = self.client.get(url)
            self.assertTrue(page.context["money_picks"])
            self.assertNotContains(page, "Below tax line")
