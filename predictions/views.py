from urllib.parse import quote
import re
import random
from collections import Counter
from itertools import groupby

from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.contrib.auth import login
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.contrib import messages
from django.core.mail import send_mail
from django.db.models import Prefetch, Count, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode
from django.conf import settings
from django.core.cache import cache
from django.contrib.staticfiles.storage import staticfiles_storage
from django.utils.cache import patch_vary_headers
from django.views.decorators.cache import never_cache
from datetime import datetime, timedelta
from django_ratelimit.decorators import ratelimit

from .models import Prediction, Profile, Match, VIPCode
from .market_picks import extract_market_candidates, edge_percent, is_credible_price, VALUE_MIN_EDGE
from . import bigger_odds, pick_engine
from .market_data import market_odds_for_leg
from .league_order import league_sort_key, league_priority, TICKER_MAX_PRIORITY
from .templatetags.predictions_extras import assign_codes
from .multibets import (
    COUNT as MULTIBET_COUNT,
)
from . import live_service
from . import multibet_service as mbs
from . import calls as call_rules
from .models import MultibetLeg
from .forms import CustomUserCreationForm

import logging

logger = logging.getLogger(__name__)


def _fetch_consensus_odds(event_external_id, market, outcome, timeout=4):
    """Best-effort consensus decimal odds from Bzzoiro. Returns float or None."""
    if not event_external_id or not market or not outcome:
        return None
    api_key = getattr(settings, "BZZOIRO_API_KEY", "") or ""
    if not api_key:
        return None
    try:
        import requests
        resp = requests.get(
            "https://sports.bzzoiro.com/api/v2/odds/",
            headers={"Authorization": f"Token {api_key}"},
            params={
                "event_id": event_external_id,
                "market": market,
                "outcome": outcome,
                "limit": 5,
            },
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        rows = (resp.json() or {}).get("results") or []
        prices = []
        for row in rows:
            price = row.get("decimal_odds")
            if price is not None:
                try:
                    prices.append(float(price))
                except (TypeError, ValueError):
                    pass
        if not prices:
            return None
        return round(sum(prices) / len(prices), 2)
    except Exception:
        logger.debug("consensus odds fetch failed", exc_info=True)
        return None



from django.contrib.auth.views import LoginView, PasswordResetView
from django.utils.decorators import method_decorator


@method_decorator(ratelimit(key="ip", rate="10/m", block=True), name="post")
class RateLimitedLoginView(LoginView):
    """Same as Django's default LoginView, but rate-limited per IP to
    reduce brute-force login attempts, plus an optional "remember me"
    that shortens the session to browser-close when unchecked."""
    template_name = "registration/login.html"
    redirect_authenticated_user = True

    def form_valid(self, form):
        response = super().form_valid(form)
        if not self.request.POST.get("remember_me"):
            self.request.session.set_expiry(0)  # expires on browser close
        messages.success(self.request, f"Welcome back, {self.request.user.username}!")
        return response


@method_decorator(ratelimit(key="ip", rate="5/h", method="POST", block=True), name="post")
class RateLimitedPasswordResetView(PasswordResetView):
    """Same as Django's default PasswordResetView, but rate-limited per
    IP -- otherwise anyone can mail-bomb an arbitrary inbox by repeatedly
    submitting their email to this form."""


@never_cache
def service_worker(request):
    """Served from the site root (see matchday/urls.py) rather than
    /static/, so the SW's default control scope covers the whole site
    instead of just /static/predictions/, and outside collectstatic so
    its filename never gets hash-renamed by ManifestStaticFilesStorage."""
    path = settings.BASE_DIR / "predictions" / "static" / "predictions" / "sw.js"
    return HttpResponse(path.read_text(), content_type="application/javascript")


@never_cache
def web_manifest(request):
    """Generated at request time so icon URLs always match whatever
    hashed filenames collectstatic actually produced, instead of the
    hardcoded paths a static manifest.json can't keep in sync with."""
    manifest = {
        "name": "MatchPro",
        "short_name": "MatchPro",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#16a34a",
        "icons": [
            {
                "src": staticfiles_storage.url("predictions/icon-192.png"),
                "sizes": "192x192",
                "type": "image/png",
            },
            {
                "src": staticfiles_storage.url("predictions/icon-512.png"),
                "sizes": "512x512",
                "type": "image/png",
            },
        ],
    }
    return JsonResponse(manifest, content_type="application/manifest+json")


def robots_txt(request):
    """Generated at request time (rather than a static template) so the
    Sitemap: line always matches whatever domain is actually serving the
    request -- a hardcoded domain here would go stale the moment the
    site moves between a custom domain and Vercel's free domain."""
    sitemap_url = request.build_absolute_uri(reverse("django.contrib.sitemaps.views.sitemap"))
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /admin/",
        "Disallow: /accounts/",
        f"Sitemap: {sitemap_url}",
    ]
    return HttpResponse("\n".join(lines), content_type="text/plain")


@never_cache
def cron_cleanup_matches(request):
    """Triggered daily by Vercel Cron (see vercel.json). Vercel sends
    'Authorization: Bearer <CRON_SECRET>' automatically when CRON_SECRET is
    set as an env var -- reject anything that doesn't match so this can't
    be triggered by a random public request."""
    from io import StringIO
    from django.core.management import call_command

    expected = f"Bearer {settings.CRON_SECRET}" if settings.CRON_SECRET else None
    if not expected or request.headers.get("Authorization") != expected:
        return HttpResponse(status=401)

    out = StringIO()
    call_command("cleanup_old_matches", stdout=out)
    # Piggy-backs on this daily run (10 minutes after the import) so market
    # data -- corner counts + bookmaker odds -- needs no third cron job.
    # Once a day: a full odds snapshot (every line seen in 48h) so lines that
    # never moved are known too; the intraday runs only fetch changes.
    call_command("sync_market_data", full=True, corners_budget=10, odds_budget=35, stdout=out)
    return HttpResponse(out.getvalue(), content_type="text/plain")


@never_cache
def cron_sync_market_data(request):
    """Same shared-secret check as the other cron views. Lets you trigger or
    schedule the market-data sync on its own (e.g. a second daily run)."""
    from io import StringIO
    from django.core.management import call_command

    expected = f"Bearer {settings.CRON_SECRET}" if settings.CRON_SECRET else None
    if not expected or request.headers.get("Authorization") != expected:
        return HttpResponse(status=401)

    out = StringIO()
    call_command("sync_market_data", stdout=out)
    return HttpResponse(out.getvalue(), content_type="text/plain")


@never_cache
def cron_refresh(request):
    """Intraday refresh, run several times a day by Vercel Cron (vercel.json).

    1. Re-imports the next 3 days' predictions, so a pick follows the
       model's latest numbers (team news, lineups) right up to kickoff --
       picks already kicked off are never touched -- and picks up scores of
       games that just finished.
    2. Spends what's left of the time budget on bookmaker odds, never-priced
       and near-kickoff games first, so prices are close to the closing line.
    Same shared-secret check as the other cron views."""
    import time
    from io import StringIO
    from django.core.management import call_command

    expected = f"Bearer {settings.CRON_SECRET}" if settings.CRON_SECRET else None
    if not expected or request.headers.get("Authorization") != expected:
        return HttpResponse(status=401)

    started = time.monotonic()
    out, err = StringIO(), StringIO()
    # Bzzoiro recalculates forecasts every ~2 hours for the next 3 days.
    call_command("import_bzzoiro", days=3, days_back=0, results_days_back=1, stdout=out, stderr=err)
    # 60 s function limit: leave ~15 s for in-flight requests and the snapshot.
    budget = int(45 - (time.monotonic() - started))
    if budget >= 5:
        call_command("sync_market_data", skip_corners=True, odds_budget=budget, stdout=out)
    else:
        out.write(f"Odds skipped: import used {45 - budget}s of the budget.\n")
    if err.getvalue().strip():
        return HttpResponse(out.getvalue() + "\nERRORS:\n" + err.getvalue(), content_type="text/plain", status=500)
    return HttpResponse(out.getvalue(), content_type="text/plain")


@never_cache
def cron_import_bzzoiro(request):
    """Triggered daily by Vercel Cron (see vercel.json). Same shared-secret
    check as cron_cleanup_matches -- see that docstring for why."""
    from io import StringIO
    from django.core.management import call_command

    expected = f"Bearer {settings.CRON_SECRET}" if settings.CRON_SECRET else None
    if not expected or request.headers.get("Authorization") != expected:
        return HttpResponse(status=401)

    out, err = StringIO(), StringIO()
    call_command("import_bzzoiro", stdout=out, stderr=err)
    if err.getvalue().strip():
        # The import reports API failures (bad key, quota, 4xx/5xx) on stderr and
        # carries on. Return 500 so Vercel marks the cron run as failed instead of
        # silently showing "success" while no new tips arrive.
        return HttpResponse(out.getvalue() + "\nERRORS:\n" + err.getvalue(), content_type="text/plain", status=500)
    return HttpResponse(out.getvalue(), content_type="text/plain")


def _vip_status(request):
    if not request.user.is_authenticated:
        return False
    if request.user.is_staff:
        return True
    try:
        return request.user.profile.is_vip_active
    except Profile.DoesNotExist:
        Profile.objects.create(user=request.user)
        return False


def _is_admin(request):
    """Multibet RESULTS (grading, history, win rates, live tracking) are
    visible to site admins (staff accounts) only."""
    return request.user.is_authenticated and request.user.is_staff


@never_cache
def accumulator(request):
    """Multibets page, free to view; the results side is admin only.

    Sub-tabs: Mix (default), 1X2, GG, Goals O/U, Corners, Draw No Bet.
    Every tab: up to 10 different multibets (never forced -- a tab can have
    fewer, or none), combined odds 4-5, 1 to 20 selections, no selection priced
    above 1.4. A match can appear in several multibets with a different pick each
    time, never twice in the same multibet.

    Admins additionally get `?date=YYYY-MM-DD` (previous days) with every leg
    and multibet graded against the final scores, the day summary and the
    live tracker. Everyone else only ever sees today's multibets, with no
    results, grading or history anywhere in the page.
    """
    is_admin = _is_admin(request)
    tab = request.GET.get("tab", mbs.DEFAULT_TAB)
    live_tabs = {slug for slug, _l, _m in mbs.TABS}
    if tab not in live_tabs and not (is_admin and tab in mbs.TAB_MARKET):
        tab = mbs.DEFAULT_TAB  # retired tabs are history-only, for admins
    today = timezone.localdate()
    day = mbs.parse_day(request.GET.get("date")) if is_admin else today
    base = reverse("accumulator")

    if request.method == "POST" and is_admin and request.POST.get("rebuild") == "1":
        # Admin button: swap today's frozen multibets for ones built under the
        # current rules (upcoming matches only).
        counts = mbs.rebuild_today()
        messages.success(request, "Rebuilt today's multibets: " + ", ".join(
            f"{mbs.TAB_LABEL[t]} {n}" for t, n in counts.items()))
        return redirect(base + ("?tab=" + tab if tab != mbs.DEFAULT_TAB else ""))

    def link(tab_slug, day_value):
        params = []
        if tab_slug != mbs.DEFAULT_TAB:
            params.append(f"tab={tab_slug}")
        if day_value != today:
            params.append(f"date={day_value.isoformat()}")
        return base + ("?" + "&".join(params) if params else "")

    tabs = [
        {"slug": slug, "label": label, "url": link(slug, day), "active": slug == tab}
        for slug, label, _market in mbs.TABS
    ]
    days = [
        {"label": d["label"], "url": link(tab, d["day"]), "active": d["day"] == day}
        for d in mbs.day_options(today)
    ]
    multibets = mbs.present(mbs.get_multibets(day, tab))
    if not is_admin:
        # Defence in depth: strip every result field before the template
        # sees it, so nothing graded can leak through the page source.
        for mb in multibets:
            mb["status"] = None
            mb["source"] = None
            for leg in mb["legs"]:
                leg["state"] = None
                leg["score"] = ""

    return render(request, "predictions/accumulator.html", {
        "is_admin": is_admin,
        "multibets": multibets,
        "summary": mbs.summarise(multibets) if is_admin else None,
        "multibet_target": MULTIBET_COUNT,
        "min_odds": mbs.tab_odds_window(tab)[0],
        "max_odds": mbs.tab_odds_window(tab)[1],
        "min_conf": mbs.tab_min_confidence(tab),
        "tier": mbs.TIERS.get(tab),
        "worth_margin_pct": round((mbs.WORTH_PLAYING_MARGIN - 1) * 100),
        "is_vip": _vip_status(request),
        "tabs": tabs,
        "days": days if is_admin else [],
        "active_tab": tab,
        "active_tab_label": mbs.TAB_LABEL[tab],
        "day": day,
        "is_today": day == today,
        "is_past": day < today,
    })


@never_cache
def home(request):
    # Old ?day=/?market= links forward permanently to their crawlable URLs.
    legacy_day, legacy_market = request.GET.get("day"), request.GET.get("market")
    if (legacy_day in _DAY_OFFSETS and legacy_day != "today") or (legacy_market in dict(MARKET_TABS) and legacy_market != "all"):
        return redirect(tips_url(legacy_day if legacy_day in _DAY_OFFSETS else "today",
                                 legacy_market if legacy_market in dict(MARKET_TABS) else "all"),
                        permanent=True)
    data = _fixtures_context(request, "free", "home")

    today_start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = today_start + timedelta(days=1)

    # Only matches that have actually kicked off recently: a stale or wrongly
    # flagged "live" row must never be pinned to the top of the page.
    now = timezone.now()
    live_qs = Match.objects.filter(
        status="live",
        kickoff__lte=now,
        kickoff__gte=now - LIVE_WINDOW,
    ).select_related("league", "home_team", "away_team").order_by("-kickoff")[:30]
    # The ticker headlines top competitions only; a lower-league cup tie is not
    # the first thing a visitor should see.
    data["live_matches"] = [m for m in live_qs if league_priority(m.league) <= TICKER_MAX_PRIORITY][:4]

    data["top_picks"] = _top_picks(data["fixtures"], limit=3)
    data["record"] = _record_summary(30)

    data["banker"] = (
        Prediction.objects.filter(
            source="bzzoiro",
            match__kickoff__gte=today_start,
            match__kickoff__lt=today_end,
            match__status="scheduled",
        )
        .select_related("match", "match__league", "match__home_team", "match__away_team")
        .order_by("-confidence", "match__kickoff", "pk")  # fixed order on ties
        .first()
    )

    data["is_vip"] = _vip_status(request)
    return render(request, "predictions/home.html", data)


# Day tabs shown above the tips list. Keys are what's passed on the
# "?day=" query string; "today" is the default when it's absent/invalid.
_DAY_OFFSETS = {
    "today": 0,
    "tomorrow": 1,
    "day2": 2,
    "day3": 3,
    "day4": 4,
    "day5": 5,
    "day6": 6,
}
_DAY_LABELS = {0: "Today", 1: "Tomorrow"}


MARKET_TABS = [
    ("all", "All Markets"),
    ("match_result", "1X2"),
    ("btts", "BTTS"),
    ("over_under", "Over/Under"),
    ("corners", "Corners"),
    ("draw_no_bet", "Draw No Bet"),
    ("score", "Correct Score"),
]


def _market_pick_for(prediction, market_type):
    """Re-derives the pick for one specific market family from a
    Prediction's stored `markets` JSON, instead of whichever market was
    globally best for that match. Returns (label, probability, odds) or
    None if that match has no data for this market."""
    if market_type == "score":
        line = (prediction.markets or {}).get("score", {}).get("most_likely")
        return (f"Correct Score: {line}", None, None) if line else None

    candidates = extract_market_candidates(
        prediction.markets, prediction.match.home_team, prediction.match.away_team
    )
    match = next((c for c in candidates if c[0] == market_type), None)
    if not match:
        return None
    _, label, probability = match
    odds = round(100 / probability, 2) if probability else None
    return (label, probability, odds)


LIVE_WINDOW = timedelta(hours=4)


def _tip_state(match, now):
    """open = not started and still schedulable; live; finished; started (kick-off
    has passed but we have no live/final status)."""
    if match.status == "finished":
        return "finished"
    if match.status == "live" and match.kickoff <= now <= match.kickoff + LIVE_WINDOW:
        return "live"
    if match.status == "scheduled" and match.kickoff > now:
        return "open"
    return "started"


def _best_tip(match, tips):
    """The match's headline tip: highest stored (calibrated) probability, newest
    first on a tie. The pick itself is chosen at import time by
    predictions/pick_engine.py; no bookmaker price is used here."""
    return max(tips, key=lambda t: (t.confidence or 0, t.created_at))


def _annotate_fixture(f, now):
    """Adds display fields: probability, fair vs market odds, real edge, state."""
    match, tip = f["match"], f["top_tip"]
    override = f.get("market_override")
    if override:
        label, conf, mtype = override["label"], override.get("probability"), _MARKET_TYPE_BY_PARAM.get(f.get("market_param"), "")
    else:
        label, conf, mtype = tip.prediction, tip.confidence, tip.market_type
    fair = round(100 / conf, 2) if conf else None
    price = market_odds_for_leg(match.market_odds, mtype, label) if mtype else None
    edge = edge_percent(conf, price)
    if not is_credible_price(conf, price):
        # Model and bookmakers disagree too much to trust the price: show neither.
        price, edge = None, None
    state = _tip_state(match, now)
    f.update({
        "label": label, "conf": conf, "market_type": mtype, "fair_odds": fair,
        "price": price, "edge": edge,
        "is_value": edge is not None and edge >= VALUE_MIN_EDGE,
        "is_top": bool(conf) and conf >= call_rules.min_confidence(),
        "state": state, "can_bet": state == "open",
        "hit": None,
    })
    f["tips"] = _risk_rows(f, state)
    if state == "finished" and not override and match.home_score is not None and match.away_score is not None:
        _, f["hit"] = _grade_prediction(tip, match.home_score, match.away_score)
    return f


def _risk_rows(f, state):
    """The card's tips ordered low, medium, high risk."""
    match, tip = f["match"], f["top_tip"]
    home, away = match.home_team.name, match.away_team.name
    main = {"label": f["label"], "conf": f["conf"], "market_type": f["market_type"],
            "odds": f["price"] or f["fair_odds"], "real": bool(f["price"])}
    rows = [main]
    if not f.get("market_override"):
        for prefix in ("alt", "big"):
            label = getattr(tip, f"{prefix}_label")
            if label:
                rows.append({"label": label, "conf": getattr(tip, f"{prefix}_confidence"),
                             "market_type": getattr(tip, f"{prefix}_market_type"),
                             "odds": getattr(tip, f"{prefix}_odds"),
                             "real": getattr(tip, f"{prefix}_real")})
    names = dict(bigger_odds.LEVELS)
    order = list(names)
    for row in rows:
        row["level"] = bigger_odds.level_for(row["conf"])
        row["level_name"] = names[row["level"]]
        row["hit"] = None
        if state == "finished" and match.home_score is not None and match.away_score is not None:
            cls = pick_engine.selection_class(row["market_type"], row["label"], home, away)
            row["hit"] = pick_engine.grade_class(cls, match.home_score, match.away_score)
    return sorted(rows, key=lambda r: order.index(r["level"]))


_MARKET_TYPE_BY_PARAM = {
    "match_result": "match_result", "btts": "btts", "over_under": "over_under",
    "corners": "corners", "draw_no_bet": "draw_no_bet", "score": "score",
}


HERO_MIN_PROB = 65   # same floor as the default list filter


def _top_picks(fixtures, limit=5, per_market=2):
    """Best upcoming picks for the hero block: highest calibrated probability
    first, at most `per_market` of one market so the list is not five identical
    picks. Bookmaker odds play no part in the ranking."""
    pool = [f for f in fixtures if f["can_bet"] and f.get("conf") and f["conf"] >= HERO_MIN_PROB]
    # A 93% pick in an obscure league is where the model is least trustworthy,
    # so the hero draws from the recognised competitions first and only dips
    # below them when fewer than `limit` qualify.
    known = [f for f in pool if league_priority(f["match"].league) < 1000]
    if len(known) >= limit:
        pool = known
    pool.sort(key=lambda f: (-f["conf"], f["match"].kickoff))
    picked, seen = [], Counter()
    for f in pool:
        if seen[f["market_type"]] >= per_market:
            continue
        picked.append(f)
        seen[f["market_type"]] += 1
        if len(picked) == limit:
            break
    # Variety first, but never leave the block short when more picks qualify.
    for f in pool:
        if len(picked) >= limit:
            break
        if f not in picked:
            picked.append(f)
    return picked


def _record_summary(days=30):
    """Homepage / how-it-works record: the tip record from track_record, the one
    definition shared with Results and /predictions/."""
    from . import track_record
    tips = track_record.summary(days)["tips"]
    return {"days": days, "hits": tips["hits"], "total": tips["total"], "hit_rate": tips["pct"]}


# ---- Crawlable list URLs (day and market pages) ----
# Market and day tabs used to be ?market=/?day= query strings, which the
# canonical tag strips, so Google could never index them. Each is now a real URL.
MARKET_SLUGS = {
    "1x2": "match_result",
    "both-teams-to-score": "btts",
    "over-under-goals": "over_under",
    "corners": "corners",
    "draw-no-bet": "draw_no_bet",
    "correct-score": "score",
}
MARKET_SLUG_BY_KEY = {v: k for k, v in MARKET_SLUGS.items()}
MARKET_TITLES = {
    "all": "Football",
    "match_result": "1X2 (match result)",
    "btts": "Both teams to score",
    "over_under": "Over/Under goals",
    "corners": "Corners",
    "draw_no_bet": "Draw no bet",
    "score": "Correct score",
}


def _day_slug(offset, today):
    if offset == 0:
        return "today"
    if offset == 1:
        return "tomorrow"
    return (today + timedelta(days=offset)).strftime("%A").lower()


def tips_url(day_key="today", market_key="all", today=None):
    """Canonical URL for a day (+ optional market) list page."""
    today = today or timezone.localdate()
    offset = _DAY_OFFSETS[day_key]
    mslug = MARKET_SLUG_BY_KEY.get(market_key)
    if offset == 0:
        return reverse("tips_page", args=[mslug]) if mslug else reverse("home")
    dslug = _day_slug(offset, today)
    if mslug:
        return reverse("tips_day_market", args=[dslug, mslug])
    return reverse("tips_page", args=[dslug])


def _resolve_day_slug(slug, today):
    """'today' / 'tomorrow' / a weekday name -> a _DAY_OFFSETS key, or None."""
    if slug == "today":
        return "today"
    if slug == "tomorrow":
        return "tomorrow"
    for key, off in _DAY_OFFSETS.items():
        if off >= 2 and _day_slug(off, today) == slug:
            return key
    # A weekday name that is today or tomorrow resolves to that day.
    for off, key in ((0, "today"), (1, "tomorrow")):
        if (today + timedelta(days=off)).strftime("%A").lower() == slug:
            return key
    return None

def _fixtures_context(request, tip_type, tabs_url_name=None, tabs_url_args=None, day_key=None, market_key=None):
    """Builds the day-tabs + market-tabs + fixtures list shared by the
    homepage and (for VIP, if ever reinstated) tips_list. tabs_url_name/
    tabs_url_args control which URL the tab links point back to, since the
    homepage and tips_list use different routes."""
    tabs_url_args = tabs_url_args or []

    day_param = day_key or request.GET.get("day", "today")
    if day_param not in _DAY_OFFSETS:
        day_param = "today"
    offset = _DAY_OFFSETS[day_param]

    market_param = market_key or request.GET.get("market", "all")
    if market_param not in dict(MARKET_TABS):
        market_param = "all"

    today = timezone.localdate()
    active_date = today + timedelta(days=offset)
    active_day_label = _DAY_LABELS.get(offset, active_date.strftime("%A"))

    day_tabs = [
        {
            "url": tips_url(key, market_param, today),
            "label": _DAY_LABELS.get(off, (today + timedelta(days=off)).strftime("%a %d")),
            "active": key == day_param,
        }
        for key, off in _DAY_OFFSETS.items()
    ]
    market_tabs = [
        {
            "url": tips_url(day_param, key, today),
            "label": label,
            "active": key == market_param,
        }
        for key, label in MARKET_TABS
    ]

    cache_key = f"predictions_list_v8_{tip_type}_{day_param}_{market_param}"
    fixtures = cache.get(cache_key)
    if fixtures is None:
        day_start = timezone.make_aware(datetime.combine(active_date, datetime.min.time()))
        day_end = day_start + timedelta(days=1)

        matches = (
            Match.objects.filter(kickoff__gte=day_start, kickoff__lt=day_end)
            .select_related("league", "home_team", "away_team")
            .prefetch_related(
                Prefetch(
                    "predictions",
                    queryset=Prediction.objects.filter(tip_type=tip_type).order_by("-confidence", "-created_at"),
                    to_attr="matching_tips",
                )
            )
            .order_by("kickoff", "pk")
        )

        fixtures = []
        for match in matches:
            tips = match.matching_tips
            if not tips:
                continue
            if market_param == "all":
                # Always surface the highest-confidence tip for the match.
                top_tip = _best_tip(match, tips)
                fixtures.append({"match": match, "top_tip": top_tip, "tips_count": len(tips)})
                continue
            top_tip = tips[0]
            picked = _market_pick_for(top_tip, market_param)
            if picked is None:
                continue  # this match has no data for the selected market -- not a "low score" exclusion, just missing data
            label, probability, odds = picked
            fixtures.append({
                "match": match,
                "top_tip": top_tip,
                "tips_count": len(tips),
                "market_override": {"label": label, "probability": probability, "odds": odds},
                "market_param": market_param,
            })

        cache.set(cache_key, fixtures, 120)

    now = timezone.now()
    fixtures = [_annotate_fixture(dict(f), now) for f in fixtures]

    # One badge code per club, unique inside its league (the crest image is the
    # normal display; the code shows when it fails to load).
    codes = assign_codes(
        (team.pk, team.name, f["match"].league_id)
        for f in fixtures for team in (f["match"].home_team, f["match"].away_team)
    )
    for f in fixtures:
        f["home_code"] = codes[f["match"].home_team.pk]
        f["away_code"] = codes[f["match"].away_team.pk]
        if f["home_code"] == f["away_code"]:                  # cross-league cup tie
            f["away_code"] = f["away_code"][:2] + "2"

    # Top leagues first, then by kick-off time within each league.
    fixtures.sort(key=lambda f: (league_sort_key(f["match"].league), f["match"].kickoff))

    fixtures_by_league = [
        {"league": league, "fixtures": list(group)}
        for league, group in groupby(fixtures, key=lambda f: f["match"].league)
    ]

    league_counts = sorted(
        Counter(f["match"].league for f in fixtures).items(),
        key=lambda kv: league_sort_key(kv[0]),
    )

    return {
        "fixtures": fixtures,
        "fixtures_by_league": fixtures_by_league,
        "tip_type": tip_type,
        "day_tabs": day_tabs,
        "market_tabs": market_tabs,
        "market_param": market_param,
        "day_param": day_param,
        "active_date": active_date,
        "active_day_label": active_day_label,
        "league_counts": league_counts,
        "tz_label": timezone.localtime().strftime("%Z") or "EAT",
        "value_min_edge": VALUE_MIN_EDGE,
    }


def tips_list(request, tip_type):
    if tip_type not in ("free", "vip"):
        return redirect("home")

    # VIP singles are retired — individual tips are free for everyone.
    # The VIP product is the Accumulator only. Always serve free tips here
    # so the bottom-nav "Tips" tab works for all users.
    if tip_type == "vip":
        query = request.META.get("QUERY_STRING", "")
        return redirect(f"{reverse('tips_list', args=['free'])}{'?' + query if query else ''}")

    context = _fixtures_context(request, "free", "tips_list", tabs_url_args=["free"])
    context["is_vip"] = _vip_status(request)
    context["tip_type"] = "free"
    return render(request, "predictions/tips_list.html", context)


def tips_page(request, first, second=None):
    """Day and market list pages: /football-tips/tomorrow/, /football-tips/btts/,
    /football-tips/saturday/over-under-goals/ ..."""
    today = timezone.localdate()
    if second is None:
        if first in MARKET_SLUGS:
            day_key, market_key = "today", MARKET_SLUGS[first]
        else:
            day_key, market_key = _resolve_day_slug(first, today), "all"
            if day_key is None:
                raise Http404("Unknown page")
            if day_key == "today":
                return redirect("home", permanent=True)
            if _day_slug(_DAY_OFFSETS[day_key], today) != first:
                return redirect(tips_url(day_key, "all", today), permanent=True)
    else:
        day_key = _resolve_day_slug(first, today)
        if day_key is None or second not in MARKET_SLUGS:
            raise Http404("Unknown page")
        market_key = MARKET_SLUGS[second]
        if day_key == "today" or _day_slug(_DAY_OFFSETS[day_key], today) != first:
            return redirect(tips_url(day_key, market_key, today), permanent=True)

    context = _fixtures_context(request, "free", day_key=day_key, market_key=market_key)
    context["is_vip"] = _vip_status(request)
    day_label = context["active_day_label"]
    date_text = context["active_date"].strftime("%d %b %Y").lstrip("0")
    market_title = MARKET_TITLES[market_key]
    n = len(context["fixtures"])
    context["page_h1"] = f"{market_title} predictions: {day_label.lower() if day_label in ('Today', 'Tomorrow') else day_label}, {date_text}"
    context["page_title"] = f"{market_title} predictions {day_label.lower() if day_label in ('Today', 'Tomorrow') else day_label} ({date_text}) — MatchPro"
    context["page_desc"] = (
        f"{n} {market_title.lower()} football predictions for {date_text}. "
        "Each pick shows the model's calibrated win probability, and every result is graded in public."
    )
    return render(request, "predictions/tips_list.html", context)


def match_tips(request, tip_type, match_id):
    """Legacy URL /tips/<type>/match/<id>/. Free tips forward permanently to the
    slugged match page; the VIP variant keeps its access check."""
    if tip_type not in ("free", "vip"):
        return redirect("home")

    if tip_type == "vip" and not _vip_status(request):
        messages.info(request, "VIP access is required to view these tips.")
        return redirect("upgrade")

    match = get_object_or_404(
        Match.objects.select_related("league", "home_team", "away_team"), pk=match_id
    )
    if tip_type == "free":
        return redirect(match.get_absolute_url(), permanent=True)
    return _render_match(request, match, tip_type)


def match_page(request, match_id, slug=""):
    """/match/<id>/<slug>/ : the canonical, indexable page for a match."""
    match = get_object_or_404(
        Match.objects.select_related("league", "home_team", "away_team"), pk=match_id
    )
    if slug != match.slug:
        return redirect(match.get_absolute_url(), permanent=True)
    return _render_match(request, match, "free")


def _render_match(request, match, tip_type):
    predictions = list(match.predictions.filter(tip_type=tip_type).order_by("-created_at"))
    if not predictions:
        if Prediction.all_objects.filter(match=match, tip_type=tip_type, withheld=True).exists():
            # Saved and shared links still work; the held pick is not shown.
            return render(request, "predictions/no_tip.html", {"match": match})
        raise Http404("No tips for this match.")

    board = []
    primary = predictions[0] if predictions else None
    if primary and primary.markets:
        from .market_picks import board_rows
        board = board_rows(
            primary.markets,
            str(match.home_team),
            str(match.away_team),
        )

    # Model vs market comparison for the primary pick
    market_odds = None
    model_odds = None
    value_edge = None
    if primary:
        from .market_picks import model_implied_odds, map_pick_to_odds_query
        model_odds = model_implied_odds(primary.confidence)
        mkt, outcome = map_pick_to_odds_query(
            primary.market_type,
            primary.prediction,
            str(match.home_team),
            str(match.away_team),
        )
        market_odds = _fetch_consensus_odds(match.external_id, mkt, outcome)
        # Expected edge in percent: model probability x bookmaker price - 1.
        value_edge = edge_percent(primary.confidence, market_odds)
        if not is_credible_price(primary.confidence, market_odds):
            market_odds, value_edge = None, None

    return render(request, "predictions/match_tips.html", {
        "match": match,
        "predictions": predictions,
        "tip_type": tip_type,
        "is_vip": _vip_status(request),
        "market_board": board,
        "model_odds": model_odds,
        "market_odds": market_odds,
        "value_edge": value_edge,
        "is_value": value_edge is not None and value_edge >= VALUE_MIN_EDGE,
    })


def tip_detail(request, pk):
    prediction = get_object_or_404(
        Prediction.objects.select_related("match", "match__league", "match__home_team", "match__away_team"),
        pk=pk,
    )
    is_vip = _vip_status(request)

    if prediction.tip_type == "vip" and not is_vip:
        messages.error(request, "This is a VIP tip. Upgrade to unlock.")
        return redirect("upgrade")

    return render(request, "predictions/tip_detail.html", {
        "prediction": prediction,
        "is_vip": is_vip,
    })


def _grade_prediction(prediction, home_score, away_score):
    """Returns (actual_result_label, was_hit) for a finished match, graded
    according to the prediction's own market_type -- a BTTS pick and a
    match_result pick need different logic to know what "correct" means."""
    market_type = prediction.market_type or "match_result"
    home_team = prediction.match.home_team
    away_team = prediction.match.away_team

    if market_type == "btts":
        actual = "BTTS: Yes" if (home_score > 0 and away_score > 0) else "BTTS: No"
        return actual, prediction.prediction == actual

    if market_type == "over_under":
        # prediction text is "Over X Goals" or "Under X Goals".
        match_line = re.search(r"(Over|Under) ([\d.]+) Goals", prediction.prediction)
        if not match_line:
            return "—", None
        line = float(match_line.group(2))
        total_goals = home_score + away_score
        actual = f"{total_goals} goals"
        if match_line.group(1) == "Under":
            return actual, total_goals < line
        return actual, total_goals > line

    if market_type == "draw_no_bet":
        if home_score == away_score:
            return "Draw (push)", None  # neither a hit nor a miss -- stake refunded in real DNB betting
        winner = str(home_team) if home_score > away_score else str(away_team)
        actual = f"Draw No Bet: {winner}"
        return actual, prediction.prediction == actual

    if market_type == "double_chance":
        # Without this branch double chance fell through to the 1X2 check below,
        # which never matches "Double Chance: X or Draw", so every one was a loss.
        from . import pick_engine
        cls = pick_engine.selection_class("double_chance", prediction.prediction, str(home_team), str(away_team))
        if cls is None:
            return "—", None
        if home_score > away_score:
            actual = "Home Win"
        elif home_score < away_score:
            actual = "Away Win"
        else:
            actual = "Draw"
        return actual, pick_engine.grade_class(cls, home_score, away_score)

    if market_type == "corners":
        match = prediction.match
        line_match = re.search(r"Corners Over ([\d.]+)", prediction.prediction)
        if match.home_corners is None or match.away_corners is None or not line_match:
            return "Not tracked", None  # the API hasn't reported a corner count
        total = match.home_corners + match.away_corners
        return f"{total} corners", total > float(line_match.group(1))

    # match_result (the default/fallback)
    if home_score > away_score:
        actual = "Home Win"
    elif home_score < away_score:
        actual = "Away Win"
    else:
        actual = "Draw"
    return actual, prediction.prediction == actual


def results(request):
    """Public accuracy history. The headline numbers come from track_record (the
    same definition the homepage and /predictions/ use, with no row cap); the
    table below lists the latest 200 graded tips."""
    from . import track_record
    lookback_days = track_record.DAYS
    rec = track_record.summary(lookback_days)
    predictions = rec["latest"]
    hits, total, hit_rate = rec["tips"]["hits"], rec["tips"]["total"], rec["tips"]["pct"]
    market_stats = rec["by_market"]

    return render(request, "predictions/results.html", {
        "predictions": predictions,
        "hits": hits,
        "total": total,
        "hit_rate": hit_rate,
        "voids": rec["tips"]["voids"],
        "calls_record": rec["calls"],
        "calls_floor": rec["floor"],
        "level_record": rec["levels"],
        "tip_count": rec["tip_count"],
        "lookback_days": lookback_days,
        "market_stats": market_stats,
        "multibet_record": mbs.record_for_days() if _is_admin(request) else [],
        "multibet_record_days": mbs.HISTORY_DAYS,
    })


def upgrade(request):
    whatsapp_url = None
    if request.user.is_authenticated and settings.WHATSAPP_NUMBER:
        message = (
            "Hi! I'd like to get VIP access on MatchPro "
            f"(username: {request.user.username})."
        )
        whatsapp_url = f"https://wa.me/{settings.WHATSAPP_NUMBER}?text={quote(message)}"

    return render(request, "predictions/upgrade.html", {
        "whatsapp_url": whatsapp_url,
    })


@login_required
def profile_view(request):
    return render(request, "predictions/profile.html", {})


@login_required
@ratelimit(key="user", rate="10/h", block=True)
def redeem_vip_code(request):
    if request.method != "POST":
        return redirect("upgrade")

    raw_code = request.POST.get("code", "").strip().upper()
    if not raw_code:
        messages.error(request, "Enter a code first.")
        return redirect("upgrade")

    try:
        vip_code = VIPCode.objects.get(code=raw_code)
    except VIPCode.DoesNotExist:
        messages.error(request, "That code isn't valid. Double-check it and try again.")
        return redirect("upgrade")

    if vip_code.is_used:
        messages.error(request, "That code has already been used.")
        return redirect("upgrade")

    profile = request.user.profile
    now = timezone.now()
    # Extend from the current expiry if VIP is still active, otherwise
    # start the clock from now.
    base = profile.vip_expires_at if profile.is_vip_active and profile.vip_expires_at else now
    profile.is_vip = True
    profile.vip_expires_at = base + timedelta(days=vip_code.duration_days)
    profile.save()

    vip_code.is_used = True
    vip_code.used_by = request.user
    vip_code.used_at = now
    vip_code.save()

    messages.success(
        request,
        f"VIP activated! You now have access until "
        f"{timezone.localtime(profile.vip_expires_at).strftime('%B %d, %Y')}.",
    )
    return redirect("home")


def _send_verification_email(request, user):
    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    verify_url = request.build_absolute_uri(
        reverse("verify_email", args=[uidb64, token])
    )
    send_mail(
        subject="Confirm your MatchPro account",
        message=(
            f"Hi {user.username},\n\n"
            "Click the link below to confirm your email and activate your "
            "MatchPro account:\n\n"
            f"{verify_url}\n\n"
            "If you didn't sign up for MatchPro, you can ignore this email."
        ),
        from_email=None,  # falls back to DEFAULT_FROM_EMAIL
        recipient_list=[user.email],
        fail_silently=False,
    )


@ratelimit(key="ip", rate="5/h", block=True)
def register(request):
    if request.method == "POST":
        form = CustomUserCreationForm(request.POST)
        if form.is_valid():
            user = form.save(commit=False)
            # Inactive until they click the emailed confirmation link --
            # Django's own login form already refuses inactive users, so
            # this alone blocks a bot/spam signup from doing anything on
            # the site until a real inbox has confirmed the address.
            user.is_active = False
            user.save()
            _send_verification_email(request, user)
            return redirect("check_email")
    else:
        form = CustomUserCreationForm()
    return render(request, "predictions/register.html", {"form": form})


def check_email(request):
    return render(request, "predictions/check_email.html")


def verify_email(request, uidb64, token):
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        user = None

    if user is not None and not user.is_active and default_token_generator.check_token(user, token):
        user.is_active = True
        user.save()
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        messages.success(request, "Email confirmed! Welcome to MatchPro.")
        return redirect("home")

    messages.error(
        request,
        "That confirmation link is invalid or has expired. "
        "Request a new one below.",
    )
    return redirect("resend_verification")


@ratelimit(key="ip", rate="5/h", block=True)
def resend_verification(request):
    if request.method == "POST":
        email = request.POST.get("email", "").strip()
        try:
            user = User.objects.get(email__iexact=email, is_active=False)
            _send_verification_email(request, user)
        except User.DoesNotExist:
            # Don't reveal whether the address is registered.
            pass
        messages.success(
            request,
            "If that email is awaiting confirmation, a new link has been sent.",
        )
        return redirect("check_email")
    return render(request, "predictions/resend_verification.html")


def flyer_png(request):
    """Public PNG flyer of the day's top free tips, for social posts
    (e.g. Facebook). Always-fresh URL: https://<site>/flyer.png
    Optional ?day=today|tomorrow|day2.. and ?n=1..3."""
    from .flyer import render_flyer

    day_param = request.GET.get("day", "today")
    offset = _DAY_OFFSETS.get(day_param, 0)
    try:
        n = max(1, min(3, int(request.GET.get("n", 3))))
    except ValueError:
        n = 3

    active_date = timezone.localdate() + timedelta(days=offset)
    day_start = timezone.make_aware(datetime.combine(active_date, datetime.min.time()))
    day_end = day_start + timedelta(days=1)

    base = (
        Prediction.objects.filter(
            tip_type="free",
            confidence__isnull=False,
            match__kickoff__gte=day_start,
            match__kickoff__lt=day_end,
            match__status="scheduled",
        )
        .select_related("match", "match__home_team", "match__away_team")
        .order_by("-confidence")
    )
    upcoming = list(base.filter(match__kickoff__gte=timezone.now())[:n])
    preds = upcoming if len(upcoming) >= n else list(base[:n])

    tips = [
        (f"{p.match.home_team.name} vs {p.match.away_team.name}", p.prediction, p.confidence)
        for p in preds
    ]
    if not tips:
        return redirect(staticfiles_storage.url("predictions/og-image.png"))

    label = "Today" if offset == 0 else ("Tomorrow" if offset == 1 else active_date.strftime("%a %d %b"))
    png = render_flyer(
        tips,
        date_label=active_date.strftime("%a %d %b"),
        title_bottom=label.upper() if offset else "TONIGHT" if timezone.localtime().hour >= 14 else "TODAY",
    )
    resp = HttpResponse(png, content_type="image/png")
    resp["Cache-Control"] = "public, max-age=600"
    return resp


def _resolve_api_day(token):
    """'today' | 'tomorrow' | 'day2'..'day6' | YYYY-MM-DD -> date, else None."""
    today = timezone.localdate()
    if token in _DAY_OFFSETS:
        return today + timedelta(days=_DAY_OFFSETS[token])
    try:
        return datetime.strptime(token, "%Y-%m-%d").date()
    except ValueError:
        return None


def api_tips(request, day="today"):
    """Public JSON of a day's top free tips (derived picks), e.g.
    /api/tips/today.json, /api/tips/tomorrow.json, /api/tips/2026-11-09.json.
    Path-based on purpose so it caches and fetches cleanly. ?n=1..10 (default 5)."""
    the_day = _resolve_api_day(day)
    if the_day is None:
        return JsonResponse({"error": "unknown day"}, status=404)
    try:
        n = max(1, min(10, int(request.GET.get("n", 5))))
    except ValueError:
        n = 5

    start, end = mbs._day_bounds(the_day)
    preds = list(
        Prediction.objects.filter(
            tip_type="free", confidence__isnull=False,
            match__kickoff__gte=max(start, timezone.now()), match__kickoff__lt=end,
            match__status="scheduled",
        ).select_related("match", "match__league", "match__home_team", "match__away_team")
        .order_by("-confidence")[:n]
    )
    resp = JsonResponse({
        "date": the_day.isoformat(),
        "count": len(preds),
        "tips": [
            {
                "match": f"{p.match.home_team} vs {p.match.away_team}",
                "league": p.match.league.name,
                "kickoff": p.match.kickoff.isoformat(),
                "pick": p.prediction,
                "market": p.market_type,
                "confidence": p.confidence,
                "odds": float(p.odds),
            }
            for p in preds
        ],
        "site": "https://www.matchpro.site/",
        "note": "Model estimates, not guarantees. 18+ Gamble responsibly.",
    }, json_dumps_params={"ensure_ascii": False})
    resp["Cache-Control"] = "public, max-age=300"
    return resp


def api_multibets(request, tab, day=None):
    """JSON of the saved multibets for a tab: /api/multibets/mix.json (today).
    Public callers get today's multibets only (picks, odds, probabilities).
    Admins also get grading -- `status`, per-leg `result` / `score`, the day
    summary -- and may pass a date: /api/multibets/gg/2026-11-06.json."""
    if tab not in mbs.TAB_MARKET:
        return JsonResponse({"error": "unknown tab"}, status=404)
    admin = _is_admin(request)
    the_day = mbs.parse_day(day) if (day and admin) else timezone.localdate()
    presented = mbs.present(mbs.get_multibets(the_day, tab))

    def leg_json(leg):
        data = {
            "match": f"{leg['match'].home_team} vs {leg['match'].away_team}",
            "kickoff": leg["match"].kickoff.isoformat(),
            "pick": leg["label"],
            "confidence": round(leg["probability"]),
            "odds": float(leg["odds"]),
            "odds_source": leg["odds_source"],
        }
        if admin:
            data["result"] = leg["state"]
            data["score"] = leg["score"]
        return data

    def mb_json(mb):
        data = {
            "number": mb["number"],
            "combined_odds": float(mb["combined_odds"]),
            "combined_probability": mb["combined_probability"],
            "legs": [leg_json(leg) for leg in mb["legs"]],
        }
        if admin:
            data["status"] = mb["status"]
            data["source"] = mb["source"]
        return data

    payload = {
        "date": the_day.isoformat(),
        "tab": tab,
        "multibets": [mb_json(mb) for mb in presented],
        "site": "https://www.matchpro.site/accumulator/",
        "note": "Model estimates, not guarantees. 18+ Gamble responsibly.",
    }
    if admin:
        payload["summary"] = mbs.summarise(presented)
    resp = JsonResponse(payload, json_dumps_params={"ensure_ascii": False})
    # Admin responses must never sit in a shared cache.
    resp["Cache-Control"] = "private, no-store" if admin else "public, max-age=120"
    patch_vary_headers(resp, ["Cookie"])
    return resp


_LIVE_CACHE_KEY = "bzzoiro-live-events"
_LIVE_CACHE_SECONDS = 15


def api_live_scores(request):
    """Live score + per-leg provisional state for today's multibets, polled
    by the Multibets page every ~30s (admins only). Only talks to the Bzzoiro
    API when some tracked match isn't finished yet, and shares one cached
    upstream response (15s) across callers.

    Always returns a `status` so the page can say WHY nothing is live:
      no_legs   no saved multibet for today has an unfinished match
      no_key    BZZOIRO_API_KEY isn't set on the server
      api_down  the live feed couldn't be reached
      none_live the feed is fine but none of our games is in play
      unparsed  the feed returned games but none had a usable id/score
      live      at least one tracked game is in play
    `?debug=1` bypasses the cache and adds raw diagnostics."""
    import requests
    from django.core.cache import cache
    from . import market_data

    if not _is_admin(request):
        return JsonResponse({"live": False, "matches": {}})

    live_service.refresh_if_due()  # keeps match status/scores (and so grading) fresh
    debug = request.GET.get("debug") == "1"
    today = timezone.localdate()
    legs = list(
        MultibetLeg.objects.filter(multibet__day=today)
        .exclude(match__status="finished").exclude(match__external_id__isnull=True)
        .select_related("match", "match__home_team", "match__away_team")
    )
    info = {"tracked_matches": len({l.match_id for l in legs}), "tracked_legs": len(legs)}

    def reply(status, matches=None, **extra):
        payload = {"live": bool(matches), "status": status, "matches": matches or {}}
        if debug:
            payload["debug"] = {**info, **extra}
        resp = JsonResponse(payload)
        resp["Cache-Control"] = "private, no-store"
        return resp

    if not legs:
        return reply("no_legs")

    api_key = getattr(settings, "BZZOIRO_API_KEY", "")
    stats, sample = {}, []
    live = None if debug else cache.get(_LIVE_CACHE_KEY)
    if live is None:
        if not api_key:
            return reply("no_key", api_key_set=False)
        from . import bzz_api
        session = bzz_api.session()
        live = market_data.fetch_live_events(session, stats=stats, raw_sample=sample)
        if live is None:
            return reply("api_down", api_key_set=True)
        cache.set(_LIVE_CACHE_KEY, live, _LIVE_CACHE_SECONDS)

    matches = {}
    for leg in legs:
        event = live.get(str(leg.match.external_id))
        if not event:
            continue
        entry = matches.setdefault(str(leg.match.external_id), {
            "score": f"{event['home']}\u2013{event['away']}",
            "minute": event["minute"],
            "period": event["period"],
            "legs": {},
        })
        entry["legs"][str(leg.id)] = mbs.live_leg_state(
            leg.market_type, leg.label, event["home"], event["away"],
            str(leg.match.home_team), str(leg.match.away_team),
        )

    if matches:
        status = "live"
    elif stats.get("raw_count") and not stats.get("parsed_count"):
        status = "unparsed"
    else:
        status = "none_live"
    return reply(
        status, matches, api_key_set=bool(api_key), live_events_in_feed=len(live),
        feed_stats=stats, raw_first_item=sample[0] if sample else None,
        tracked_external_ids=sorted({str(l.match.external_id) for l in legs})[:20],
    )


@never_cache
def api_tick(request):
    """Fire-and-forget ping from every page (matchpro.js, at most once per
    10 minutes per browser). Runs the between-cron odds sweep + tip-hold
    check when one is due; costs one cache lookup otherwise."""
    live_service.maintenance_if_due()
    return HttpResponse(status=204)


def api_live_tips(request):
    """Live / final state of the tips shown on a page, public.

    GET /api/live-tips.json?tip=<match_id>|<pick label>&tip=...   (max 60)
    The page asks about the picks it displays; for each one we return
    {state, score, minute, final}. If any asked-about match has started, a
    throttled refresh (once per 30s for everybody) first pulls fresh scores,
    so a game settles within about a minute of full time."""
    wanted = []
    for raw in request.GET.getlist("tip")[:60]:
        match_id, _, label = raw.partition("|")
        if match_id.isdigit() and label:
            wanted.append((int(match_id), label))
    if not wanted:
        return JsonResponse({"tips": {}})

    matches = {
        m.id: m for m in Match.objects.filter(id__in={w[0] for w in wanted})
        .select_related("home_team", "away_team")
    }
    now = timezone.now()
    if any(m.kickoff <= now and m.status != "finished" for m in matches.values()):
        live_service.refresh_if_due()
        matches = {
            m.id: m for m in Match.objects.filter(id__in=list(matches))
            .select_related("home_team", "away_team")
        }

    tips = {}
    for match_id, label in wanted:
        m = matches.get(match_id)
        if m:
            tips[f"{match_id}|{label}"] = live_service.tip_state(m, label)
    resp = JsonResponse({"tips": tips})
    resp["Cache-Control"] = "public, max-age=10"
    return resp


_CALLS_DATES = ("yesterday", "today", "tomorrow", "week", "all")


def _calls_window(date_param, today):
    """(start_date, end_date_exclusive) in local calendar days; None = unbounded."""
    if date_param == "yesterday":
        return today - timedelta(days=1), today
    if date_param == "tomorrow":
        return today + timedelta(days=1), today + timedelta(days=2)
    if date_param == "week":
        return today, today + timedelta(days=7)
    if date_param == "all":
        return None, None
    return today, today + timedelta(days=1)


def _calls_matches(start, end):
    """One row per match whose PUBLISHED tip clears the calls floor. The pick is
    the same one the homepage and Results show, graded by the same function,
    so the three pages can no longer disagree about a match."""
    from . import calls as C

    floor = C.min_confidence()
    qs = (
        Match.objects.filter(predictions__source="bzzoiro")
        .exclude(status="postponed")
        .distinct()
        .select_related("league", "home_team", "away_team")
        .prefetch_related(
            Prefetch("predictions", queryset=Prediction.objects.filter(source="bzzoiro"), to_attr="bz_preds")
        )
        .order_by("kickoff")
    )
    if start is not None:
        qs = qs.filter(
            kickoff__gte=timezone.make_aware(datetime.combine(start, datetime.min.time())),
            kickoff__lt=timezone.make_aware(datetime.combine(end, datetime.min.time())),
        )
    rows = []
    for match in qs:
        tips = [p for p in match.bz_preds if p.market_type != "corners"]
        if not tips:
            continue
        tip = _best_tip(match, tips)
        if (tip.confidence or 0) < floor:
            continue
        finished = match.status == "finished" and match.home_score is not None and match.away_score is not None
        hit = _grade_prediction(tip, match.home_score, match.away_score)[1] if finished else None
        top = {"market_type": tip.market_type, "label": tip.prediction, "pct": int(tip.confidence), "hit": hit}
        rows.append({"match": match, "calls": [top], "top": top, "more": 0})
    return rows


def _calls_record():
    """Record shown on /predictions/: the 80%+ subset of the shared tip record,
    plus the whole-tip record so both numbers are visible and defined."""
    from . import track_record
    rec = track_record.summary()
    c, tips = rec["calls"], rec["tips"]
    return {
        "right": c["hits"], "wrong": c["losses"], "graded": c["total"], "matches": c["total"],
        "voids": c["voids"], "pct": c["pct"], "days": rec["days"], "floor": rec["floor"],
        "all_pct": tips["pct"], "all_hits": tips["hits"], "all_total": tips["total"],
    }


def calls_page(request):
    from . import calls as C

    today = timezone.localdate()
    date_param = request.GET.get("date", "today")
    if date_param not in _CALLS_DATES:
        date_param = "today"
    start, end = _calls_window(date_param, today)
    all_rows = _calls_matches(start, end)

    leagues = {}
    for r in all_rows:
        leagues[r["match"].league_id] = r["match"].league.name
    league_id = request.GET.get("league", "")
    league_id = int(league_id) if league_id.isdigit() else None
    rows = [r for r in all_rows if league_id is None or r["match"].league_id == league_id]

    right, wrong = C.tally(r["calls"] for r in rows)
    played_calls = right + wrong
    for r in rows:
        r["top_hit"] = r["top"]["hit"]
        r["played"] = r["match"].status == "finished" and r["match"].home_score is not None

    return render(request, "predictions/calls.html", {
        "rows": rows,
        "date_param": date_param,
        "date_tabs": [("yesterday", "Yesterday"), ("today", "Today"), ("tomorrow", "Tomorrow"), ("week", "This week"), ("all", "All")],
        "leagues": sorted(leagues.items(), key=lambda kv: kv[1]),
        "league_id": league_id,
        "floor": int(C.min_confidence()),
        "record": _calls_record(),
        "played_right": right,
        "played_total": played_calls,
        "show_dates": date_param in ("week", "all"),
    })


def how_it_works(request):
    return render(request, "predictions/how_it_works.html", {
        "value_min_edge": VALUE_MIN_EDGE,
        "record": _record_summary(30),
    })


def _proxy_logo(kind, ext):
    """Serve a team/league crest from our own domain. Browsers (and Vercel's
    CDN, via s-maxage) cache it, so we never hotlink the provider per page view
    and a provider outage or change falls back to the initials badge. `ext` is
    an int from the URL converter, so nothing user-controlled reaches the
    upstream URL except digits."""
    import requests
    resp = HttpResponse(status=404)
    resp["Cache-Control"] = "public, max-age=300, s-maxage=3600"
    try:
        r = requests.get(
            f"https://sports.bzzoiro.com/img/{kind}/{int(ext)}/",
            params={"bg": "transparent"}, timeout=4,
            headers={"User-Agent": "MatchPro/1.0 (+logo cache)"},
        )
    except requests.RequestException:
        return resp
    ctype = r.headers.get("Content-Type", "")
    if r.status_code != 200 or not ctype.startswith("image/") or len(r.content) > 500_000:
        return resp
    out = HttpResponse(r.content, content_type=ctype)
    out["Cache-Control"] = "public, max-age=86400, s-maxage=604800, stale-while-revalidate=2592000"
    return out


def team_logo(request, ext):
    return _proxy_logo("team", ext)


def league_logo(request, ext):
    return _proxy_logo("league", ext)


def pick_report(request):
    """Staff-only plain-text backtest, so it can be run from a browser.
    /staff/pick-report/?days=120 (default 120, max 365 to stay inside the
    serverless time limit). Anyone who is not staff gets a 404."""
    if not (request.user.is_authenticated and request.user.is_staff):
        raise Http404()
    from .pick_backtest import run_report
    try:
        days = max(14, min(int(request.GET.get("days", 120)), 365))
    except ValueError:
        days = 120
    from . import bzz_api
    left = bzz_api.remaining()
    quota = f"Bzzoiro requests left today: {left if left is not None else 'not reported yet'}"
    response = HttpResponse("\n".join([quota, ""] + list(run_report(days))), content_type="text/plain; charset=utf-8")
    response["Cache-Control"] = "no-store"
    response["X-Robots-Tag"] = "noindex"
    return response
