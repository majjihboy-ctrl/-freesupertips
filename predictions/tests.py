"""
Basic regression tests for the predictions app.

Run with: python manage.py test predictions
(or `pytest` if pytest-django is configured)

Rewritten against the current schema: the old Tip/TipLeg pair was replaced
by the single-market `Prediction` model (free-text market + odds -- e.g.
"Over 2.5 Goals", "BTTS Yes", "5+ Corners" -- not a fixed 1X2 pick), there
is no `stats` view in this codebase, the old fixed 1X2/win-probability
fields on Match were removed since `Prediction` already covers this, and
Stripe was replaced with manually-issued VIPCode redemption -- so tests
for all of those were removed rather than left broken.

These cover:
- VIP code redemption
- Prediction display / sitemap rendering
"""
import decimal

from django.contrib.auth.models import User
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone
from datetime import timedelta

from .models import League, Team, Match, Prediction, Profile, VIPCode


def _make_match(**overrides):
    league = League.objects.create(name="Premier League", country="England")
    home = Team.objects.create(name="Home FC", short_name="HOM", league=league)
    away = Team.objects.create(name="Away FC", short_name="AWY", league=league)
    defaults = dict(
        league=league,
        home_team=home,
        away_team=away,
        kickoff=timezone.now(),
        status="scheduled",
    )
    defaults.update(overrides)
    return Match.objects.create(**defaults)


class PredictionModelTests(TestCase):
    def setUp(self):
        self.match = _make_match()

    def test_prediction_str_includes_match_and_market(self):
        pred = Prediction.objects.create(
            match=self.match, tip_type="free", prediction="Over 2.5 Goals",
            odds=decimal.Decimal("1.85"),
        )
        self.assertIn("Over 2.5 Goals", str(pred))
        self.assertIn(str(self.match), str(pred))

    def test_default_tip_type_is_free(self):
        pred = Prediction.objects.create(
            match=self.match, prediction="Home Win", odds=decimal.Decimal("1.75"),
        )
        self.assertEqual(pred.tip_type, "free")

    def test_predictions_ordered_newest_first(self):
        older = Prediction.objects.create(
            match=self.match, prediction="1X", odds=decimal.Decimal("1.25"),
        )
        newer = Prediction.objects.create(
            match=self.match, prediction="X2", odds=decimal.Decimal("1.35"),
        )
        self.assertEqual(list(Prediction.objects.all()), [newer, older])


class VIPCodeRedemptionTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(
            username="bettor", email="bettor@example.com", password="pw12345!"
        )
        Profile.objects.get_or_create(user=self.user)
        self.client.force_login(self.user)  # axes needs a request for login(); force_login skips auth backends

    def test_code_self_generates_when_blank(self):
        code = VIPCode.objects.create(duration_days=30)
        self.assertEqual(len(code.code), 10)

    def test_valid_code_grants_vip_for_its_duration(self):
        code = VIPCode.objects.create(duration_days=7)
        response = self.client.post(reverse("redeem_vip_code"), {"code": code.code})
        self.assertRedirects(response, reverse("home"))

        self.user.profile.refresh_from_db()
        self.assertTrue(self.user.profile.is_vip)
        self.assertAlmostEqual(
            self.user.profile.vip_expires_at,
            timezone.now() + timedelta(days=7),
            delta=timedelta(seconds=5),
        )

        code.refresh_from_db()
        self.assertTrue(code.is_used)
        self.assertEqual(code.used_by, self.user)

    def test_code_redemption_is_case_insensitive_and_trims_whitespace(self):
        code = VIPCode.objects.create(duration_days=7)
        response = self.client.post(
            reverse("redeem_vip_code"), {"code": f"  {code.code.lower()}  "}
        )
        self.assertRedirects(response, reverse("home"))
        self.user.profile.refresh_from_db()
        self.assertTrue(self.user.profile.is_vip)

    def test_already_used_code_is_rejected(self):
        code = VIPCode.objects.create(duration_days=7, is_used=True)
        response = self.client.post(reverse("redeem_vip_code"), {"code": code.code})
        self.assertRedirects(response, reverse("upgrade"))
        self.user.profile.refresh_from_db()
        self.assertFalse(self.user.profile.is_vip)

    def test_unknown_code_is_rejected(self):
        response = self.client.post(reverse("redeem_vip_code"), {"code": "NOTAREALCODE"})
        self.assertRedirects(response, reverse("upgrade"))
        self.user.profile.refresh_from_db()
        self.assertFalse(self.user.profile.is_vip)

    def test_valid_code_extends_existing_active_vip(self):
        self.user.profile.is_vip = True
        self.user.profile.vip_expires_at = timezone.now() + timedelta(days=5)
        self.user.profile.save()

        code = VIPCode.objects.create(duration_days=10)
        self.client.post(reverse("redeem_vip_code"), {"code": code.code})

        self.user.profile.refresh_from_db()
        self.assertAlmostEqual(
            self.user.profile.vip_expires_at,
            timezone.now() + timedelta(days=15),
            delta=timedelta(seconds=5),
        )


class ViewsTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()  # fixture lists are cached; do not leak between tests
        self.match = _make_match(status="live")

    def test_home_view_renders(self):
        Prediction.objects.create(
            match=self.match, tip_type="free", prediction="Home Win",
            odds=decimal.Decimal("1.75"),
        )
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)

    def test_tips_list_free_shows_free_predictions_only(self):
        Prediction.objects.create(
            match=self.match, tip_type="free", prediction="Home Win",
            odds=decimal.Decimal("1.75"),
        )
        Prediction.objects.create(
            match=self.match, tip_type="vip", prediction="Away Win",
            odds=decimal.Decimal("2.40"),
        )
        self.match.kickoff = timezone.now()
        self.match.save()
        response = self.client.get(reverse("tips_list", args=["free"]))
        self.assertEqual(response.status_code, 200)
        # One fixture; its only tip is the free one (VIP singles are not listed).
        fixtures = response.context["fixtures"]
        self.assertEqual(len(fixtures), 1)
        self.assertEqual(fixtures[0]["tips_count"], 1)

    def test_tips_list_vip_redirects_to_free_list(self):
        # VIP singles are retired; the old URL forwards to the free list.
        response = self.client.get(reverse("tips_list", args=["vip"]))
        self.assertRedirects(response, reverse("tips_list", args=["free"]))

    def test_tip_detail_vip_blocks_non_vip_user(self):
        pred = Prediction.objects.create(
            match=self.match, tip_type="vip", prediction="Away Win",
            odds=decimal.Decimal("2.40"),
        )
        response = self.client.get(reverse("tip_detail", args=[pred.pk]))
        self.assertRedirects(response, reverse("upgrade"))

    def test_tips_list_groups_predictions_into_fixtures(self):
        self.match.kickoff = timezone.now()
        self.match.save()
        Prediction.objects.create(
            match=self.match, tip_type="free", prediction="Home Win",
            odds=decimal.Decimal("1.75"),
        )
        Prediction.objects.create(
            match=self.match, tip_type="free", prediction="Over 2.5",
            odds=decimal.Decimal("1.90"),
        )
        response = self.client.get(reverse("tips_list", args=["free"]))
        self.assertEqual(response.status_code, 200)
        fixtures = response.context["fixtures"]
        self.assertEqual(len(fixtures), 1)
        self.assertEqual(fixtures[0]["tips_count"], 2)

    def test_match_tips_view_renders_and_links_resolve(self):
        self.match.kickoff = timezone.now()
        self.match.save()
        Prediction.objects.create(
            match=self.match, tip_type="free", prediction="Home Win",
            odds=decimal.Decimal("1.75"),
        )
        response = self.client.get(
            reverse("match_tips", args=["free", self.match.pk]), follow=True
        )  # legacy URL forwards to the slugged match page
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["predictions"]), 1)

    def test_match_tips_404s_when_no_tips_of_that_type(self):
        response = self.client.get(
            reverse("match_tips", args=["free", self.match.pk]), follow=True
        )
        self.assertEqual(response.status_code, 404)


class SitemapTests(TestCase):
    def test_sitemap_renders_without_error(self):
        match = _make_match()
        Prediction.objects.create(
            match=match, tip_type="free", prediction="Home Win",
            odds=decimal.Decimal("1.75"),
        )
        response = self.client.get("/sitemap.xml")
        self.assertEqual(response.status_code, 200)

class SeoMetaTests(TestCase):
    """Link-preview and canonical tags must be absolute / query-free."""

    def test_og_image_is_absolute_and_canonical_has_no_query(self):
        resp = self.client.get("/?day=tomorrow&market=btts&utm_source=fb", follow=True)  # legacy URL 301s to /football-tips/tomorrow/btts/
        html = resp.content.decode()
        self.assertRegex(html, r'property="og:image" content="https?://[^"]+/static/[^"]*og-image[^"]*\.png"')
        self.assertRegex(html, r'name="twitter:image" content="https?://')
        self.assertRegex(html, r'rel="canonical" href="https?://[^"?]+"')
        self.assertRegex(html, r'property="og:url" content="https?://[^"?]+"')
        self.assertNotIn("Matchday Pro", html)

    def test_no_pepeta_or_bigcat_links_or_banners(self):
        for url in ("/", "/accumulator/", "/results/"):
            html = self.client.get(url).content.decode().lower()
            self.assertNotIn("pepeta", html, url)
            self.assertNotIn("bigcatpartners", html, url)


class TwentyTwoBetTests(TestCase):
    def test_22bet_links_are_on_home_accumulator_and_footer(self):
        for url in ("/", "/accumulator/"):
            html = self.client.get(url).content.decode()
            self.assertIn("che.fluxbrox.com/redirect.aspx?pid=194768&amp;bid=1490&amp;lpid=36", html, url)
            self.assertIn("Mozzart", html, url)
        footer = self.client.get("/results/").content.decode()
        self.assertIn("22Bet", footer)
        self.assertIn("renderImage.aspx?pid=194768&amp;bid=1490", footer)
        self.assertNotIn("pepeta", footer.lower())


class DesignUpgradeTests(TestCase):
    def test_one_stylesheet_is_linked(self):
        html = self.client.get("/").content.decode()
        self.assertIn("predictions/site.css", html)
        for old in ("styles.css", "theme.css", "upgrade.css", "matchpro.css", "mobile.css"):
            self.assertNotIn(f"predictions/{old}", html)

    def test_stylesheet_file_exists_and_covers_both_themes(self):
        from pathlib import Path
        css = (Path(__file__).parent / "static" / "predictions" / "site.css").read_text()
        self.assertIn('[data-theme="light"]', css)
        self.assertIn('[data-theme="dark"]', css)
        self.assertIn("prefers-reduced-motion", css)


class VipOffSaleTests(TestCase):
    def test_no_vip_button_or_prices_while_off_sale(self):
        from django.test import override_settings
        with override_settings(VIP_ON_SALE=False):
            home = self.client.get("/").content.decode()
            self.assertNotIn("mp-vip-cta", home)
            page = self.client.get("/upgrade/").content.decode()
            self.assertIn("VIP isn't open yet", page)
            self.assertNotIn("Ksh", page)

    def test_switch_reopens_vip(self):
        from django.test import override_settings
        with override_settings(VIP_ON_SALE=True):
            self.assertIn("mp-vip-cta", self.client.get("/").content.decode())
            self.assertIn("Ksh 500", self.client.get("/upgrade/").content.decode())


class HeroTests(TestCase):
    def test_home_has_a_visible_headline(self):
        html = self.client.get("/").content.decode()
        self.assertIn('id="mp-hero-title"', html)
        self.assertNotIn('<h1 class="visually-hidden">', html)
