"""One place to talk to the Bzzoiro API with the daily quota in mind.

The free football plan allows 7,500 requests per UTC day. Every response
carries the remaining allowance in the IETF `RateLimit` header, e.g.
    RateLimit: "football";r=7213;t=52800
(r = requests left, t = seconds until the midnight-UTC reset). Each session
made here records that header in the cache, and the callers ask allow(kind)
before optional work, so the site backs off long before a 429 can stop the
tip import:

    core   tip import / results      runs unless the quota is gone
    live   live scores               needs  800 left
    odds   odds sweeps               needs 1500 left
    extra  corners, odds back-fill   needs 2500 left

When no header has been seen yet the answer is "allowed".
"""
import re

import requests
from django.conf import settings
from django.core.cache import cache

API_BASE = "https://sports.bzzoiro.com/api/v2"
QUOTA_KEY = "bzz-quota-v1"
THRESHOLDS = {"core": 1, "live": 800, "odds": 1500, "extra": 2500}

_RL_RE = re.compile(r"r=(\d+)(?:;t=(\d+))?")


def _record(resp, *args, **kwargs):
    """requests response hook: remember the remaining daily allowance."""
    try:
        if resp.status_code == 429:
            body = resp.json() if resp.content else {}
            if (body or {}).get("code") == "taster_exhausted":
                wait = int(resp.headers.get("Retry-After") or 3600)
                cache.set(QUOTA_KEY, {"r": 0}, max(60, wait))
            return resp
        m = _RL_RE.search(resp.headers.get("RateLimit") or "")
        if m:
            reset = int(m.group(2) or 3600)
            cache.set(QUOTA_KEY, {"r": int(m.group(1))}, max(60, min(reset, 86400)))
    except Exception:
        pass
    return resp


def session():
    """A requests.Session with the API token and the quota hook, or None when
    no key is configured."""
    api_key = getattr(settings, "BZZOIRO_API_KEY", "")
    if not api_key:
        return None
    s = requests.Session()
    s.headers.update({"Authorization": f"Token {api_key}"})
    if isinstance(getattr(s, "hooks", None), dict):
        s.hooks.setdefault("response", []).append(_record)
    return s


def remaining():
    """Requests left today as last reported, or None if unknown."""
    data = cache.get(QUOTA_KEY)
    return None if data is None else data.get("r")


def allow(kind):
    left = remaining()
    return left is None or left >= THRESHOLDS.get(kind, 1)
