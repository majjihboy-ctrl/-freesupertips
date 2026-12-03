from datetime import timedelta

from django.contrib.sitemaps import Sitemap
from django.urls import reverse
from django.utils import timezone

from .models import Match


class MatchSitemap(Sitemap):
    """Slugged match pages for fixtures with a free tip, from three days back to
    a week ahead. Older pages stay reachable but stop crowding the sitemap."""
    changefreq = "hourly"
    priority = 0.8

    def items(self):
        now = timezone.now()
        return (Match.objects
                .filter(kickoff__gte=now - timedelta(days=3), kickoff__lte=now + timedelta(days=7),
                        predictions__tip_type="free")
                .select_related("league", "home_team", "away_team")
                .distinct()
                .order_by("-kickoff"))

    def lastmod(self, obj):
        return obj.kickoff


class StaticViewSitemap(Sitemap):
    priority = 0.5
    changefreq = "weekly"

    def items(self):
        return ["home", "calls", "results", "how_it_works", "accumulator"]

    def location(self, item):
        return reverse(item)


class TipsPagesSitemap(Sitemap):
    """Every day page and market page (plus day x market combinations)."""
    priority = 0.6
    changefreq = "daily"

    def items(self):
        from .views import _DAY_OFFSETS, MARKET_SLUG_BY_KEY, tips_url
        today = timezone.localdate()
        urls = []
        for day_key in _DAY_OFFSETS:
            urls.append(tips_url(day_key, "all", today))
            for market_key in MARKET_SLUG_BY_KEY:
                urls.append(tips_url(day_key, market_key, today))
        return sorted(set(urls))

    def location(self, item):
        return item
