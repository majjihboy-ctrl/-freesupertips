from django.contrib import admin
from django.urls import path, include
from django.contrib.sitemaps.views import sitemap
from predictions.sitemaps import MatchSitemap, StaticViewSitemap, TipsPagesSitemap
from predictions.views import (
    RateLimitedLoginView,
    RateLimitedPasswordResetView,
    service_worker,
    web_manifest,
    flyer_png,
    robots_txt,
    cron_cleanup_matches,
    cron_import_bzzoiro,
    cron_sync_market_data,
    cron_refresh,
    api_tips,
    api_multibets,
    api_live_scores,
    api_live_tips,
    api_tick,
)

sitemaps = {
    "matches": MatchSitemap,
    "static": StaticViewSitemap,
    "tips_pages": TipsPagesSitemap,
}

urlpatterns = [
    path("admin/", admin.site.urls),
    # Override the default LoginView/PasswordResetView from
    # django.contrib.auth.urls with rate-limited versions; must be listed
    # before the include() below so they take precedence.
    path("accounts/login/", RateLimitedLoginView.as_view(), name="login"),
    path("accounts/password_reset/", RateLimitedPasswordResetView.as_view(), name="password_reset"),
    path("accounts/", include("django.contrib.auth.urls")),
    # Served from the root (not /static/) so the service worker's default
    # scope covers the whole site, and outside collectstatic so its
    # filename never gets hash-renamed by ManifestStaticFilesStorage.
    path("sw.js", service_worker, name="service_worker"),
    # Generated at request time so its icon URLs always match whatever
    # hashed filenames collectstatic actually produced.
    path("manifest.json", web_manifest, name="web_manifest"),
    # Daily social-media flyer image of the top free tips.
    path("flyer.png", flyer_png, name="flyer_png"),
    # Hit daily by Vercel Cron (see vercel.json "crons") to delete matches
    # once their day has ended.
    path("cron/cleanup-matches/", cron_cleanup_matches, name="cron_cleanup_matches"),
    # Hit daily by Vercel Cron to pull fixtures + model predictions from
    # sports.bzzoiro.com.
    path("cron/import-bzzoiro/", cron_import_bzzoiro, name="cron_import_bzzoiro"),
    # Corner counts + bookmaker odds (also run by the cleanup cron).
    path("cron/sync-market-data/", cron_sync_market_data, name="cron_sync_market_data"),
    # Intraday: today's/tomorrow's picks + odds, several times a day.
    path("cron/refresh/", cron_refresh, name="cron_refresh"),
    # Public JSON of our derived picks (handy for social posts / bots).
    path("api/tips/<str:day>.json", api_tips, name="api_tips"),
    path("api/live-scores.json", api_live_scores, name="api_live_scores"),
    path("api/live-tips.json", api_live_tips, name="api_live_tips"),
    path("api/tick/", api_tick, name="api_tick"),
    path("api/multibets/<str:tab>.json", api_multibets, name="api_multibets"),
    path("api/multibets/<str:tab>/<str:day>.json", api_multibets, name="api_multibets_day"),
    path("", include("predictions.urls")),
    path("robots.txt", robots_txt, name="robots_txt"),
    path("sitemap.xml", sitemap, {"sitemaps": sitemaps}, name="django.contrib.sitemaps.views.sitemap"),
]
