from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from predictions.league_order import league_priority, league_sort_key
from predictions.market_picks import edge_percent, is_value_pick
from predictions.models import League, Match, Prediction, Team
from predictions.templatetags.predictions_extras import team_initials


class EdgeTests(SimpleTestCase):
    def test_high_confidence_at_short_odds_is_not_value(self):
        self.assertAlmostEqual(edge_percent(89, 1.13), 0.6, places=1)
        self.assertFalse(is_value_pick(89, 1.13))

    def test_real_edge_is_value(self):
        self.assertTrue(is_value_pick(62, 1.75))  # 0.62 * 1.75 - 1 = +8.5%

    def test_no_market_price_means_no_value_claim(self):
        self.assertFalse(is_value_pick(95, None))
        self.assertIsNone(edge_percent(95, None))


class HelperTests(SimpleTestCase):
    def test_initials_do_not_collide(self):
        names = ["Daegu FC", "Dundee FC", "Manchester United", "Muğlaspor",
                 "Eintracht Frankfurt", "Sporting Gijón", "Manchester City"]
        codes = [team_initials(n) for n in names]
        self.assertEqual(len(set(codes)), len(codes), codes)

    def test_league_order(self):
        class L:
            def __init__(self, n): self.name = n
        ordered = sorted([L("Colombia Primera A"), L("Premier League"), L("Copa del Rey"), L("Brasileirão")], key=league_sort_key)
        self.assertEqual(ordered[0].name, "Premier League")
        self.assertTrue(league_priority(L("Premier League")) < league_priority(L("Colombia Primera A")))


class HomeRedesignTests(TestCase):
    def setUp(self):
        from predictions.test_utils import freeze_clock
        freeze_clock(self, hour=14)   # "70 minutes ago" must still be today, whatever time the suite runs
        cache.clear()
        self.now = timezone.now()
        self.lg = League.objects.create(name="Premier League", country="England", external_id="1")
        self.lg2 = League.objects.create(name="Colombia Primera A", country="Colombia", external_id="2")

    def _match(self, ext, league, kickoff, home, away, status="scheduled", odds=None, scores=None):
        h = Team.objects.create(name=home, short_name=home[:3], league=league, external_id=f"h{ext}")
        a = Team.objects.create(name=away, short_name=away[:3], league=league, external_id=f"a{ext}")
        m = Match.objects.create(league=league, home_team=h, away_team=a, kickoff=kickoff, status=status,
                                 external_id=ext, market_odds={"odds": odds} if odds else None)
        if scores:
            m.home_score, m.away_score = scores
            m.save()
        return m

    def _pred(self, m, label, market_type, conf, odds="1.20"):
        return Prediction.objects.create(match=m, tip_type="free", prediction=label, odds=Decimal(odds),
                                         confidence=conf, market_type=market_type, source="bzzoiro")

    def _local(self, hours):
        return self.now + timedelta(hours=hours)

    def _today_at(self, hour):
        """A fixed hour of today's local date, so ordering tests do not depend
        on what time of day the suite runs (now + 8h falls on tomorrow late in the day)."""
        return timezone.localtime(self.now).replace(hour=hour, minute=0, second=0, microsecond=0)

    def test_value_badge_only_with_real_edge_and_no_row_ctas(self):
        k = self._local(5)
        m1 = self._match("e1", self.lg, k, "Arsenal", "Brentford", odds={"over_15_goals": 1.13})
        self._pred(m1, "Over 1.5 Goals", "over_under", 89)
        m2 = self._match("e2", self.lg, k + timedelta(hours=1), "Chelsea", "Palace", odds={"home_win": 1.80})
        self._pred(m2, "Home Win", "match_result", 62)
        html = self.client.get(reverse("home"), {"day": "today"}).content.decode()
        # Only the second tip (62% at 1.80 = +11.6%) is value.
        self.assertEqual(html.count('class="value-chip"'), html.count("Value +12%"))
        self.assertNotIn("Place on 22Bet", html)
        self.assertNotIn("Place on Mozzart", html)

    def test_started_match_has_no_bet_button_and_shows_state(self):
        m = self._match("e3", self.lg, self.now - timedelta(minutes=70), "Liverpool", "Fulham",
                        status="live", scores=(1, 2))
        self._pred(m, "Over 1.5 Goals", "over_under", 80)
        html = self.client.get(reverse("home")).content.decode()
        self.assertNotIn("Bet on Mozzart", html)
        self.assertIn("LIVE 1–2", html)

    def test_live_then_upcoming_then_finished(self):
        done = self._match("e4", self.lg, self._today_at(10), "Spurs", "West Ham", status="finished", scores=(1, 0))
        late = self._match("e5", self.lg, self._today_at(20), "Villa", "Wolves")
        soon = self._match("e6", self.lg2, self._today_at(16), "Cali", "Millonarios")
        same = self._match("e7", self.lg, self._today_at(16), "Leeds", "Hull")
        live = self._match("e8", self.lg2, self.now - timedelta(minutes=30), "Pasto", "Junior", status="live", scores=(0, 0))
        for m in (done, late, soon, same, live):
            self._pred(m, "Home Win", "match_result", 70)
        html = self.client.get(reverse("home")).content.decode()
        html = html[html.index('<div class="mp-match-list">'):]
        order = [html.index(n) for n in ("Pasto", "Leeds", "Cali", "Villa", "Spurs")]
        self.assertEqual(order, sorted(order))

    def test_meta_description_and_branding(self):
        html = self.client.get(reverse("home")).content.decode()
        self.assertNotIn('name="keywords"', html)
        self.assertIn("Filter by date", html)
        self.assertIn("How the model works", html)

    def test_how_it_works_page(self):
        r = self.client.get(reverse("how_it_works"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Win probability")

    def test_logo_proxy_rejects_non_numeric(self):
        r = self.client.get("/img/team/abc/")
        self.assertEqual(r.status_code, 404)
