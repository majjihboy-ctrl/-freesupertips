from django import template
from django.urls import reverse
import hashlib
import unicodedata
from django.templatetags.static import static as _static
import re

register = template.Library()


@register.filter
def get_item(dictionary, key):
    return dictionary.get(key)


@register.filter
def short_pick(label):
    """
    Compact market labels for mobile cards.
    'Draw No Bet: Internacional de Bogotá' -> 'DNB · Home' is not always possible
    without side context, so we shorten generically:
      Draw No Bet: Team Name  -> DNB · Team Name (truncated)
      Over 1.5 Goals          -> O1.5
      Over 2.5 Goals          -> O2.5
      BTTS: Yes / No          -> BTTS Yes / BTTS No
      Corners Over 9.5        -> Corners O9.5
      Home Win / Away Win / Draw stay as-is
    """
    if not label:
        return label
    text = str(label).strip()

    m = re.match(r"^Over\s+([\d.]+)\s+Goals$", text, re.I)
    if m:
        return f"O{m.group(1)}"

    m = re.match(r"^Under\s+([\d.]+)\s+Goals$", text, re.I)
    if m:
        return f"U{m.group(1)}"

    m = re.match(r"^Corners\s+Over\s+([\d.]+)$", text, re.I)
    if m:
        return f"Corners O{m.group(1)}"

    m = re.match(r"^BTTS:\s*(Yes|No)$", text, re.I)
    if m:
        return f"BTTS {m.group(1).title()}"

    m = re.match(r"^Draw No Bet:\s*(.+)$", text, re.I)
    if m:
        name = m.group(1).strip()
        # Prefer short last token if very long
        if len(name) > 14:
            parts = name.split()
            name = parts[-1] if parts else name[:12]
        return f"DNB · {name}"

    return text


@register.filter
def team_logo_url(team):
    """Bzzoiro public image proxy — no auth required."""
    if team is None:
        return ""
    ext = getattr(team, "external_id", None)
    if not ext:
        return ""
    return reverse("team_logo", args=[ext]) if str(ext).isdigit() else ""


@register.filter
def league_logo_url(league):
    if league is None:
        return ""
    ext = getattr(league, "external_id", None)
    if not ext:
        return ""
    return reverse("league_logo", args=[ext]) if str(ext).isdigit() else ""


_GENERIC_WORDS = {"fc", "cf", "sc", "afc", "ac", "cd", "fk", "sk", "club", "the", "de", "la", "el", "real"}


def _ascii(text):
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


@register.filter
def team_initials(team):
    """Three-letter badge text built from the team NAME so that look-alike
    clubs do not collide (Daegu FC -> DAE, Dundee FC -> DUN, Man United -> MUN,
    Man City -> MCI). Used only when no crest image is available."""
    name = _ascii(str(getattr(team, "name", team) or "")).strip()
    words = [w for w in name.replace("-", " ").split() if w]
    core = [w for w in words if w.lower().strip(".") not in _GENERIC_WORDS] or words
    if not core:
        return "?"
    if len(core) == 1:
        return core[0][:3].upper()
    return (core[0][0] + core[-1][:2]).upper()


@register.filter
def team_color(team):
    """A stable badge colour per team. The stored default colour is shared by
    most clubs, so derive one from the name unless a custom colour was set."""
    stored = getattr(team, "crest_color", "") or ""
    if stored and stored.lower() != "#1a3a5c":
        return stored
    digest = hashlib.md5(str(getattr(team, "name", team)).encode()).digest()
    hue = digest[0] * 360 // 256
    return f"hsl({hue}, 38%, 32%)"


@register.filter
def pct(value):
    try:
        return f"{float(value):.0f}"
    except (TypeError, ValueError):
        return ""


@register.filter
def conf_tier(value):
    """CSS modifier for high-confidence picks."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ""
    if v >= 80:
        return "is-hot"
    if v >= 70:
        return "is-strong"
    return ""



@register.simple_tag
def market_board(markets, home_name="Home", away_name="Away"):
    """Full probability board groups for match detail."""
    from predictions.market_picks import board_rows
    return board_rows(markets, home_name, away_name)


@register.simple_tag(takes_context=True)
def abs_static(context, path):
    """Absolute URL for a static file. Open Graph / Twitter card crawlers
    (Facebook, X, WhatsApp) ignore relative image URLs, so link previews
    need the full https://host/static/... form."""
    request = context.get("request")
    url = _static(path)
    return request.build_absolute_uri(url) if request else url


@register.simple_tag(takes_context=True)
def canonical_url(context):
    """Canonical URL = scheme + host + path, without the query string, so
    ?day=/?market=/tracking parameters don't each become their own page."""
    request = context.get("request")
    return request.build_absolute_uri(request.path) if request else ""


# Affiliate tracking links live in one place so a link change is a one-line edit.
AFFILIATE_LINKS = {
    "22bet": "https://che.fluxbrox.com/redirect.aspx?pid=194768&bid=1490&lpid=36",
    # 1x1 hidden impression pixel the 22Bet network asks to ship with its link
    "22bet_pixel": "https://che.fluxbrox.com/renderImage.aspx?pid=194768&bid=1490",
}


@register.simple_tag
def aff_url(name):
    return AFFILIATE_LINKS[name]
