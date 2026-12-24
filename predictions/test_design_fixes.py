import decimal
from datetime import timedelta
from types import SimpleNamespace

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from predictions import track_record
from predictions.models import League, Match, Prediction, Team
from predictions.templatetags.predictions_extras import assign_codes, badge_candidates, pick_label
from predictions.test_utils import freeze_clock


def _match(home, away):
    return SimpleNamespace(home_team=home, away_team=away)


class PickLabelTests(SimpleTestCase):
    def test_goals_corners_btts(self):
        self.assertEqual(pick_label("Over 2.5 Goals"), "Over 2.5 goals")
        self.assertEqual(pick_label("Under 3.5 Goals"), "Under 3.5 goals")
        self.assertEqual(pick_label("Corners Over 9.5"), "Over 9.5 corners")
        self.assertEqual(pick_label("BTTS: Yes"), "Both teams to score: Yes")

    def test_full_team_names_never_last_word_only(self):
        self.assertEqual(pick_label("Draw No Bet: Birmingham City"), "Draw no bet: Birmingham City")
        self.assertEqual(pick_label("Draw No Bet: Forest Green Rovers"), "Draw no bet: Forest Green Rovers")
        self.assertEqual(pick_label("Double Chance: Brighton & Hove Albion or Draw"), "Brighton & Hove Albion or draw")
        self.assertEqual(pick_label("Double Chance: A or B"), "A or B")

    def test_home_away_use_the_team_name(self):
        m = _match("Leeds United", "Ipswich Town")
        self.assertEqual(pick_label("Home Win", m), "Leeds United to win")
        self.assertEqual(pick_label("Away Win", m), "Ipswich Town to win")
        self.assertEqual(pick_label("Draw", m), "Draw")
        self.assertEqual(pick_label("Home Win"), "Home win")   # no match context


class UniqueBadgeTests(SimpleTestCase):
    def test_same_fixture_clubs_never_share_a_code(self):
        codes = assign_codes([(1, "Al-Fayha", "L"), (2, "Al-Fateh", "L")])
        self.assertNotEqual(codes[1], codes[2])

    def test_same_league_clashes_are_resolved(self):
        teams = [(1, "Barnsley", "FA"), (2, "Barrow AFC", "FA"), (3, "Altrincham FC", "NL"),
                 (4, "Aldershot Town", "NL"), (5, "Aldershot Town B", "NL")]
        codes = assign_codes(teams)
        for league in ("FA", "NL"):
            in_league = [codes[t[0]] for t in teams if t[2] == league]
            self.assertEqual(len(in_league), len(set(in_league)), (league, in_league))

    def test_different_leagues_may_share(self):
        codes = assign_codes([(1, "Barcelona", "A"), (2, "Barnsley", "B")])
        self.assertEqual(codes[1], "BAR")
        self.assertEqual(codes[2], "BAR")   # different leagues never appear side by side

    def test_known_codes_keep_theirs(self):
        codes = assign_codes([(1, "Chesterfield", "A"), (2, "Chelsea", "A")])
        self.assertEqual(codes[2], "CHE")

    def test_candidates_are_distinct_three_letter_codes(self):
        cands = badge_candidates("Koninklijke Lierse Sportkring")
        self.assertEqual(len(cands), len(set(cands)))
        self.assertTrue(all(len(c) == 3 and c.isalpha() for c in cands))

    def test_assignment_is_deterministic(self):
        teams = [(i, n, "L") for i, n in enumerate(["Al-Fayha", "Al-Fateh", "Alanyaspor", "Aston Villa"])]
        self.assertEqual(assign_codes(teams), assign_codes(list(reversed(teams))))


class HomeDesignTests(TestCase):
    def setUp(self):
        freeze_clock(self)
        cache.clear()
        self.big = League.objects.create(name="Premier League", country="England")
        self.small = League.objects.create(name="Nigeria Premier Football League", country="Nigeria")
        self.now = timezone.now()

    def _fixture(self, league, home, away, conf, label="Home Win", mtype="match_result", hours=2):
        h = Team.objects.create(name=home, short_name=home[:3].upper(), league=league)
        a = Team.objects.create(name=away, short_name=away[:3].upper(), league=league)
        m = Match.objects.create(league=league, home_team=h, away_team=a, status="scheduled",
                                 kickoff=self.now + timedelta(hours=hours))
        Prediction.objects.create(match=m, tip_type="free", prediction=label, market_type=mtype,
                                  odds=decimal.Decimal("1.30"), confidence=conf, source="bzzoiro")
        return m

    def _html(self):
        return self.client.get("/").content.decode()

    def test_hero_prefers_recognised_leagues_over_obscure_high_probability(self):
        self._fixture(self.small, "Enugu Rangers", "Inter Lagos", 93)
        for i, c in enumerate((80, 78, 76)):
            self._fixture(self.big, f"Home {i}", f"Away {i}", c)
        html = self._html()
        hero = html[html.index('class="mp-hero"'):html.index('class="mp-list-section"')]
        self.assertNotIn("Enugu Rangers", hero)
        # the strongest pick in the hero card, the next two as spotlight cards
        self.assertEqual(hero.count('class="mp-hero-pick"'), 1)
        self.assertEqual(hero.count('class="mp-spotlight"'), 2)
        self.assertIn("More top picks", hero)

    def test_hero_dips_into_other_leagues_when_short(self):
        self._fixture(self.small, "Enugu Rangers", "Inter Lagos", 93)
        self._fixture(self.big, "Home 0", "Away 0", 80)
        html = self._html()
        hero = html[html.index('class="mp-hero"'):html.index('class="mp-list-section"')]
        self.assertIn("Enugu Rangers", hero)

    def test_labels_use_full_names_and_one_style(self):
        self._fixture(self.big, "Charlton Athletic", "Birmingham City", 80,
                      label="Draw No Bet: Birmingham City", mtype="draw_no_bet")
        html = self._html()
        self.assertIn("Draw no bet: Birmingham City", html)
        self.assertNotIn("DNB ·", html)

    def test_one_price_column_and_value_carries_the_bookmaker_price(self):
        self._fixture(self.big, "Home 0", "Away 0", 80)
        html = self._html()
        self.assertIn("Model price", html)
        self.assertNotIn("Market odds", html)
        self.assertNotIn("Fair odds", html)

    def test_every_league_gets_a_section_with_a_count(self):
        for n in range(8):
            league = League.objects.create(name=f"Premier League {n}", country="X")
            self._fixture(league, f"H{n}", f"A{n}", 80)
        html = self._html()
        self.assertEqual(html.count("data-league-section"), 8)
        self.assertEqual(html.count('class="mp-league-count"'), 8)

    def test_default_filter_is_65_with_a_select_not_49_chips(self):
        self._fixture(self.big, "Home 0", "Away 0", 80)
        for n in range(1, 6):   # the league menu appears from six leagues up
            league = League.objects.create(name=f"League {n}", country="X")
            self._fixture(league, f"H{n}", f"A{n}", 80)
        html = self._html()
        # matchpro.js starts at 65%; the chips and the hidden-count note must exist
        self.assertIn('id="mp-confidence-filter"', html)
        self.assertIn('data-min="65"', html)
        self.assertIn('id="mp-filter-note"', html)
        self.assertIn('id="mp-league-search"', html)

    def test_badges_unique_inside_a_league(self):
        self._fixture(self.big, "Al-Fayha", "Al-Fateh", 80)
        html = self._html()
        row = html[html.index("Al-Fayha") - 400:html.index("Al-Fayha") + 600]
        self.assertNotRegex(row, r">ALF</span>[\s\S]*>ALF</span>")


class HonestyAndChromeTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def test_empty_record_shows_no_invented_win_rate(self):
        html = self.client.get(reverse("home")).content.decode()
        self.assertIn("No graded picks yet", html)
        self.assertNotIn("77% Win Rate", html)
        self.assertNotIn("366/477", html)

    def test_no_demo_checkout_in_page(self):
        html = self.client.get(reverse("home")).content.decode()
        self.assertNotIn("vip-modal", html)
        self.assertNotIn("STK", html)
        # VIP is off sale by default, so the page must not push people to pay
        self.assertNotIn(reverse("upgrade"), html)

    def test_signed_in_header_says_profile(self):
        from django.contrib.auth import get_user_model
        u = get_user_model().objects.create_user("t", "t@example.com", "pw-12345-x")
        self.client.force_login(u)
        html = self.client.get(reverse("home")).content.decode()
        self.assertIn('href="%s">Profile</a>' % reverse("profile"), html)


class SmallBugTests(TestCase):
    def setUp(self):
        freeze_clock(self)
        cache.clear()
        self.league = League.objects.create(name="Premier League", country="England")
        self.n = 0

    def _tip(self, hours, **match_kw):
        self.n += 1
        h = Team.objects.create(name=f"Home {self.n}", short_name="HOM", league=self.league)
        a = Team.objects.create(name=f"Away {self.n}", short_name="AWY", league=self.league)
        match_kw.setdefault("status", "scheduled")
        m = Match.objects.create(league=self.league, home_team=h, away_team=a,
                                 kickoff=timezone.now() + timedelta(hours=hours), **match_kw)
        p = Prediction.objects.create(match=m, source="bzzoiro", prediction="Over 1.5 Goals",
                                      market_type="over_under", odds=decimal.Decimal("1.30"), confidence=80)
        return m, p

    def test_result_dated_in_the_future_is_not_in_the_record(self):
        self._tip(24 * 100, status="finished", home_score=1, away_score=0)
        self.assertEqual(track_record.summary()["tip_count"], 0)

    def test_held_tip_page_explains_instead_of_404(self):
        m, p = self._tip(3)
        Prediction.all_objects.filter(pk=p.pk).update(withheld=True)
        r = self.client.get(m.get_absolute_url())
        self.assertContains(r, "No tip for this match")
        self.assertNotContains(r, "Over 1.5")

    def test_counts_and_league_menu_match_the_day(self):
        self._tip(3)
        r = self.client.get("/")
        self.assertContains(r, "1 fixture ·")
        self.assertNotContains(r, "More leagues")
