"""Short multibets: the builder, the public record and the staff report."""
import random
from datetime import datetime, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from . import multibet_service as mbs
from .models import League, Match, Multibet, MultibetLeg, Prediction, Team
from .multibet_small import assemble
from .test_accumulator_view import _priced
from .test_utils import freeze_clock


def leg(i, chance=70, odds=1.42, **kw):
    return {"match_id": i, "league_id": i, "market_type": "over_under", "label": f"L{i}", "probability": chance,
            "odds": odds, "odds_source": "market", "kickoff": i, **kw}


class BuilderTests(SimpleTestCase):
    def test_sizes_and_windows(self):
        options = [leg(i) for i in range(6)]
        two, three = assemble(options, "double"), assemble(options, "treble")
        self.assertEqual((len(two), len(two[0]["legs"]), two[0]["combined_odds"]), (3, 2, 2.02))
        self.assertEqual((len(three), len(three[0]["legs"]), three[0]["combined_odds"]), (2, 3, 2.86))
        self.assertEqual(two[0]["combined_probability"], 49.0)

    def test_the_likeliest_slip_wins_not_the_best_value(self):
        # legs 3 and 4 have the higher chance x odds, 1 and 2 the higher chance
        options = [leg(1, 73, 1.36), leg(2, 73, 1.36), leg(3, 68, 1.55), leg(4, 68, 1.55)]
        self.assertEqual([o["match_id"] for o in assemble(options, "double")[0]["legs"]], [1, 2])

    def test_up_to_six_slips_likeliest_first_and_no_match_twice(self):
        options = [leg(i, 66 + i % 7, round(100 / (66 + i % 7), 2)) for i in range(40)]
        for tab in ("double", "treble"):
            slips = assemble(options, tab)
            self.assertEqual([s["number"] for s in slips], [1, 2, 3, 4, 5, 6])
            chances = [s["combined_probability"] for s in slips]
            self.assertEqual(chances, sorted(chances, reverse=True))
            ids = [l["match_id"] for s in slips for l in s["legs"]]
            self.assertEqual(len(ids), len(set(ids)))

    def test_unfit_legs_are_never_used(self):
        for bad in (leg(2, odds_source="model"), leg(2, 64, 1.55), leg(2, 80, 1.42), leg(2, 66, 1.35),
                    leg(2, 82, 1.22), leg(2, 65, 1.62), leg(2, market_type="draw_no_bet"),
                    leg(2, market_type="double_chance"), leg(2, league_id=1), leg(1, label="other")):
            self.assertEqual(assemble([leg(1), bad], "double"), [], bad)

    def test_many_short_prices_do_not_crowd_out_a_treble(self):
        options = [leg(i, 78, 1.26) for i in range(60)] + [leg(100 + i, 68, 1.5) for i in range(3)]
        self.assertGreaterEqual(assemble(options, "treble")[0]["combined_odds"], 2.5)

    def test_slip_profit(self):
        self.assertEqual(mbs.slip_profit([("won", 1.5), ("won", Decimal("1.40"))]), 1.1)
        self.assertEqual(mbs.slip_profit([("won", 1.5), ("void", 1.4)]), 0.5)
        self.assertEqual(mbs.slip_profit([("lost", 1.5), ("pending", 1.4)]), -1.0)
        self.assertEqual(mbs.slip_profit([("void", 1.5), ("void", 1.4)]), 0.0)
        self.assertIsNone(mbs.slip_profit([("won", 1.5), ("pending", 1.4)]))


class RecordTests(TestCase):
    def setUp(self):
        cache.clear()
        self.league = League.objects.create(name="L", country="C")
        self.home, self.away = (Team.objects.create(name=n, short_name=n, league=self.league) for n in ("Ajax", "PSV"))

    def slip(self, days_ago, goals, tab="double", source="live", status="finished"):
        day = timezone.localdate() - timedelta(days=days_ago)
        mb = Multibet.objects.create(day=day, tab=tab, number=1, combined_odds=Decimal("2.10"),
                                     combined_probability=49, source=source)
        for n, odds in enumerate(("1.40", "1.50")):
            m = Match.objects.create(league=self.league, home_team=self.home, away_team=self.away, status=status,
                                     home_score=goals, away_score=0, kickoff=timezone.now() - timedelta(days=days_ago))
            MultibetLeg.objects.create(multibet=mb, match=m, market_type="over_under", label="Over 1.5 Goals",
                                       probability=70, odds=Decimal(odds), odds_source="market", position=n)

    def test_losses_count_and_rebuilt_or_retired_slips_do_not(self):
        self.slip(1, 2)
        self.slip(2, 0)
        self.slip(3, 0)
        self.slip(4, 2, source="reconstructed")
        self.slip(5, 2, tab="ten")
        self.slip(6, 2, status="live")
        self.slip(70, 2)
        record = mbs.public_record()
        self.assertEqual((record["won"], record["lost"], record["profit"]), (1, 2, -0.9))
        html = self.client.get(reverse("accumulator")).content.decode()
        self.assertEqual((html.count(">Won</b>"), html.count(">Lost</b>")), (1, 2))
        self.assertIn("-0.90", html)

    def test_long_records_are_folded_but_complete(self):
        for days_ago in range(1, 15):
            self.slip(days_ago, 0)
        html = self.client.get(reverse("accumulator")).content.decode()
        self.assertIn("Show all 14 results", html)
        self.assertEqual(html.count(">Lost</b>"), 14)

    def test_empty_record_says_so(self):
        self.assertContains(self.client.get(reverse("accumulator")), "No finished slips yet")


class ReportTests(TestCase):
    def test_staff_only_and_compares_old_with_new(self):
        freeze_clock(self)
        url = reverse("multibet_report")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(get_user_model().objects.create_user("boss", password="pw", is_staff=True))
        self.assertContains(self.client.get(url), "only 0 finished matches")
        rng = random.Random(3)
        leagues = [League.objects.create(name=f"L{n}", country="C") for n in range(5)]
        midnight = timezone.make_aware(datetime.combine(timezone.localdate(), datetime.min.time()))
        for i in range(200):
            markets, prices = _priced(rng)
            home, away = (Team.objects.create(name=f"{s}{i}", short_name=f"{s}{i}", league=leagues[i % 5]) for s in "HA")
            m = Match.objects.create(league=leagues[i % 5], home_team=home, away_team=away, status="finished",
                                     home_score=rng.randint(0, 3), away_score=rng.randint(0, 3), market_odds=prices,
                                     kickoff=midnight - timedelta(days=1 + i // 20, hours=-12))
            Prediction.objects.create(match=m, source="bzzoiro", tip_type="free", prediction="Home Win",
                                      odds=Decimal("1.5"), confidence=70, markets=markets)
        text = self.client.get(url, {"days": "junk"}).content.decode()
        for part in ("Old: 10+ odds", "New: 2 matches", "New: 3 matches", "bet as singles", "too few to judge"):
            self.assertIn(part, text)
        self.assertFalse(Multibet.objects.exists())     # a report never saves slips
