import decimal
from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from predictions.models import Match, Prediction
from predictions.tests import _make_match
from predictions.test_utils import freeze_clock
from predictions.views import tips_url


def _tip(match, label="Over 2.5 Goals", market="over_under", conf=80):
    return Prediction.objects.create(
        match=match, tip_type="free", prediction=label, market_type=market,
        odds=decimal.Decimal("1.25"), confidence=conf, source="bzzoiro",
    )


class DayAndMarketUrlTests(TestCase):
    def setUp(self):
        freeze_clock(self)
        cache.clear()

    def test_legacy_query_urls_forward_permanently(self):
        r = self.client.get("/?day=tomorrow")
        self.assertEqual((r.status_code, r["Location"]), (301, "/football-tips/tomorrow/"))
        r = self.client.get("/?market=btts")
        self.assertEqual((r.status_code, r["Location"]), (301, "/football-tips/both-teams-to-score/"))

    def test_market_page_renders_with_own_h1_and_canonical(self):
        r = self.client.get("/football-tips/both-teams-to-score/")
        html = r.content.decode()
        self.assertEqual(r.status_code, 200)
        self.assertIn("<h1", html)
        self.assertIn("Both teams to score predictions", html)
        self.assertRegex(html, r'rel="canonical" href="https?://[^"]+/football-tips/both-teams-to-score/"')

    def test_tomorrow_and_day_market_pages(self):
        self.assertEqual(self.client.get("/football-tips/tomorrow/").status_code, 200)
        self.assertEqual(self.client.get("/football-tips/tomorrow/over-under-goals/").status_code, 200)

    def test_today_aliases_forward(self):
        r = self.client.get("/football-tips/today/")
        self.assertEqual((r.status_code, r["Location"]), (301, "/"))
        r = self.client.get("/football-tips/today/corners/")
        self.assertEqual((r.status_code, r["Location"]), (301, "/football-tips/corners/"))

    def test_weekday_pages(self):
        today = timezone.localdate()
        far = (today + timedelta(days=3)).strftime("%A").lower()
        self.assertEqual(self.client.get(f"/football-tips/{far}/").status_code, 200)
        same = today.strftime("%A").lower()
        r = self.client.get(f"/football-tips/{same}/")
        self.assertEqual((r.status_code, r["Location"]), (301, "/"))

    def test_unknown_slugs_404(self):
        self.assertEqual(self.client.get("/football-tips/bogus/").status_code, 404)
        self.assertEqual(self.client.get("/football-tips/tomorrow/bogus/").status_code, 404)

    def test_every_tab_links_to_a_crawlable_url(self):
        r = self.client.get("/")
        for tab in r.context["day_tabs"] + r.context["market_tabs"]:
            self.assertNotIn("?", tab["url"])
        self.assertEqual(tips_url("today", "all"), "/")

    def test_market_page_lists_the_market_pick(self):
        m = _make_match(kickoff=timezone.now() + timedelta(hours=1))
        tip = _tip(m)
        tip.markets = {"over_under": {"prob_over_15": 82, "prob_over_25": 64, "prob_over_35": 30}}
        tip.save()
        html = self.client.get("/football-tips/over-under-goals/").content.decode()
        self.assertIn("Home FC", html)


class SlugMatchPageTests(TestCase):
    def setUp(self):
        freeze_clock(self)
        cache.clear()
        self.match = _make_match(kickoff=timezone.now() + timedelta(hours=3))
        _tip(self.match)

    def test_slug_has_teams_league_and_date(self):
        slug = self.match.slug
        self.assertTrue(slug.startswith("home-fc-vs-away-fc-prediction-premier-league-"), slug)

    def test_canonical_page_renders(self):
        r = self.client.get(self.match.get_absolute_url())
        self.assertEqual(r.status_code, 200)
        self.assertRegex(r.content.decode(), r'rel="canonical" href="https?://[^"]+/match/%d/[a-z0-9-]+/"' % self.match.pk)

    def test_wrong_slug_forwards_to_canonical(self):
        r = self.client.get(f"/match/{self.match.pk}/not-the-slug/")
        self.assertEqual(r.status_code, 301)
        self.assertEqual(r["Location"], self.match.get_absolute_url())

    def test_old_url_forwards_permanently(self):
        r = self.client.get(f"/tips/free/match/{self.match.pk}/")
        self.assertEqual(r.status_code, 301)
        self.assertEqual(r["Location"], self.match.get_absolute_url())

    def test_unknown_match_404(self):
        self.assertEqual(self.client.get("/match/999999/x/").status_code, 404)

    def test_sitemap_lists_match_and_day_pages(self):
        xml = self.client.get("/sitemap.xml").content.decode()
        self.assertIn(self.match.get_absolute_url(), xml)
        self.assertIn("/football-tips/tomorrow/", xml)
        self.assertNotIn("/tips/vip/", xml)

    def test_home_cards_link_to_slugged_pages(self):
        html = self.client.get("/").content.decode()
        self.assertIn(self.match.get_absolute_url(), html)
        self.assertNotIn("/tips/free/match/", html)


class PredictionOfTheDayTests(TestCase):
    def setUp(self):
        freeze_clock(self)
        cache.clear()
        for i in range(5):
            m = _make_match(kickoff=timezone.now() + timedelta(hours=2 + i))
            _tip(m, conf=90 - i)

    def test_three_clean_cards_without_bet_buttons(self):
        html = self.client.get("/").content.decode()
        hero = html[html.index('class="pod home-pod"'):html.index('class="pod home-pod"') + 6000]
        hero = hero[:hero.index("</section>")]
        self.assertEqual(hero.count('class="pod-card"'), 3)
        self.assertEqual(hero.count("View prediction"), 3)
        self.assertNotIn("Mozzart", hero)
        self.assertNotIn("market odds", hero)
