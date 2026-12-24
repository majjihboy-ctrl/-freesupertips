from django import template
from django.urls import reverse
import hashlib
from functools import lru_cache
from django.conf import settings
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


# Words that carry no identity ("FC", "SC", "Real" ...). Dropped before a badge
# code is derived so "FC Slovan Liberec" and "Slovan Liberec" get the same code.
_GENERIC_WORDS = {
    "fc", "cf", "sc", "afc", "ac", "cd", "ud", "fk", "sk", "sv", "vfl", "vfb", "tsv",
    "rb", "ssc", "as", "us", "sl", "cp", "ca", "ce", "cr", "sd", "rc", "rcd", "ad",
    "club", "the", "de", "la", "el", "of", "do", "da", "del", "di", "von", "and",
    "1.", "1", "al", "el",
}

# Words that tell two clubs of the same town apart ("Dundee FC" vs "Dundee United").
# They are kept so the badge differs: Dundee -> DUN, Dundee United -> DUU.
_QUALIFIERS = {
    "united", "city", "town", "rovers", "wanderers", "athletic", "albion", "county",
    "rangers", "hotspur", "palace", "villa", "forest", "wednesday", "orient", "argyle",
    "b", "ii", "iii", "u19", "u21", "u23", "women", "reserves",
}

# Familiar three-letter codes for clubs fans already know by them. Keys are
# lower-cased ASCII names. Anything not listed falls back to the derived code.
KNOWN_CODES = {
    "arsenal": "ARS", "aston villa": "AVL", "bournemouth": "BOU", "brentford": "BRE",
    "brighton & hove albion": "BHA", "brighton": "BHA", "burnley": "BUR", "chelsea": "CHE",
    "crystal palace": "CRY", "everton": "EVE", "fulham": "FUL", "leeds united": "LEE",
    "liverpool": "LIV", "liverpool fc": "LIV", "manchester city": "MCI",
    "manchester united": "MUN", "newcastle united": "NEW", "nottingham forest": "NFO",
    "sunderland": "SUN", "tottenham hotspur": "TOT", "tottenham": "TOT",
    "west ham united": "WHU", "wolverhampton wanderers": "WOL", "wolves": "WOL",
    "hull city": "HUL", "leicester city": "LEI", "ipswich town": "IPS",
    "real madrid": "RMA", "fc barcelona": "BAR", "barcelona": "BAR",
    "atletico madrid": "ATM", "real sociedad": "RSO", "villarreal": "VIL",
    "athletic club": "ATH", "sevilla": "SEV", "real betis": "BET", "valencia": "VAL",
    "celta vigo": "CEL", "getafe": "GET", "osasuna": "OSA", "girona": "GIR",
    "mallorca": "MLL", "granada": "GRA", "almeria": "ALM", "cadiz": "CAD",
    "bayern munich": "BAY", "borussia dortmund": "BVB", "rb leipzig": "RBL",
    "bayer 04 leverkusen": "LEV", "eintracht frankfurt": "SGE", "vfl wolfsburg": "WOB",
    "sc freiburg": "SCF", "fc augsburg": "AUG", "vfl bochum 1848": "BOC",
    "1. fc kaiserslautern": "FCK", "juventus": "JUV", "inter": "INT", "ac milan": "MIL",
    "napoli": "NAP", "as roma": "ROM", "lazio": "LAZ", "atalanta": "ATA",
    "fiorentina": "FIO", "como": "COM", "cremonese": "CRE", "paris saint-germain": "PSG",
    "olympique marseille": "OM", "olympique lyonnais": "OL", "as monaco": "MON",
    "celtic": "CEL", "rangers": "RAN", "heart of midlothian": "HOM", "hibernian": "HIB",
    "aberdeen": "ABE", "dundee fc": "DUN", "dundee": "DUN", "dundee united": "DUU",
    "kilmarnock": "KIL", "motherwell": "MOT", "st. mirren": "STM", "st. johnstone": "STJ",
    "falkirk fc": "FAL", "falkirk": "FAL", "benfica": "BEN", "sl benfica b": "BEB",
    "sporting cp": "SCP", "sporting cp b": "SPB", "fc porto": "FCP",
    "genk": "GNK", "gent": "GNT", "corinthians": "COR", "coritiba": "CFC",
    "jong az": "JAZ", "jong ajax": "JAJ",
}


def _ascii(text):
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def badge_code(name):
    """Three-letter badge text for a club name. Deterministic, ASCII, and built so
    look-alike clubs differ: the town word is kept and a qualifier ("United",
    "B") is folded in instead of being thrown away."""
    clean = _ascii(str(name or "")).strip()
    if not clean:
        return "?"
    known = KNOWN_CODES.get(clean.lower())
    if known:
        return known

    tokens = [re.sub(r"[^A-Za-z0-9]", "", w) for w in clean.replace("-", " ").split()]
    tokens = [t for t in tokens if t]
    def keep(t):
        low = t.lower()
        if low in _QUALIFIERS:
            return True
        return low not in _GENERIC_WORDS and not t.isdigit() and len(t) > 1

    core = [t for t in tokens if keep(t)] or tokens
    if not core:
        return "?"

    qualifier = next((t for t in core[1:] if t.lower() in _QUALIFIERS), None)
    base = [t for t in core if t is not qualifier]
    first = base[0] if base else core[0]

    if qualifier:
        # "Dundee United" -> DU + U, "Sporting CP B" -> SP + B
        return (first[:2] + qualifier[0]).upper()
    if len(base) >= 3:
        return (base[0][0] + base[1][0] + base[2][0]).upper()
    if len(base) == 2:
        return (base[0][:2] + base[1][0]).upper()
    return first[:3].upper()


def _core_tokens(name):
    clean = _ascii(str(name or "")).strip()
    tokens = [re.sub(r"[^A-Za-z0-9]", "", w) for w in clean.replace("-", " ").split()]
    tokens = [t for t in tokens if t]
    core = [t for t in tokens
            if t.lower() in _QUALIFIERS or (t.lower() not in _GENERIC_WORDS and not t.isdigit() and len(t) > 1)]
    return core or tokens


def badge_candidates(name):
    """Distinct badge codes for one club, best first. The first is badge_code();
    the rest are fall-backs used only when a page would otherwise show two clubs
    with the same code."""
    seen = []

    def add(code):
        code = (code or "").upper()[:3]
        if len(code) == 3 and code.isalpha() and code not in seen:
            seen.append(code)
            return True
        return False

    add(badge_code(name))
    core = _core_tokens(name)
    first, last = (core[0], core[-1]) if core else ("", "")
    add(first[:3])
    add(last[:3])
    add(first[:2] + last[:1])
    add(first[:1] + last[:2])
    add("".join(t[0] for t in core[:3]))
    consonants = re.sub(r"[AEIOUaeiou]", "", first)
    add(first[:1] + consonants[1:3])
    add(first[:1] + last[:1] + (first[1:2] or last[1:2]))
    for extra in range(len(first) - 2):
        add(first[extra:extra + 3])
    return seen


def assign_codes(teams):
    """teams: iterable of (team_id, name, group). Returns {team_id: code} with
    every code unique inside its group (the league), so two clubs in one
    competition never share a badge. Familiar codes (ARS, MCI ...) keep theirs."""
    out, used = {}, {}
    ordered = sorted(
        {t[0]: t for t in teams}.values(),
        key=lambda t: (0 if _ascii(str(t[1])).lower() in KNOWN_CODES else 1, str(t[1])),
    )
    for team_id, name, group in ordered:
        taken = used.setdefault(group, set())
        for code in badge_candidates(name):
            if code not in taken:
                break
        else:
            base = badge_code(name)[:2] or "XX"
            code = next((f"{base}{n}" for n in range(2, 10) if f"{base}{n}" not in taken), base)
        taken.add(code)
        out[team_id] = code
    return out


@register.filter
def pick_label(label, match=None):
    """Plain, consistent pick text: 'Over 2.5 goals', 'Draw no bet: Leeds United',
    'Brighton & Hove Albion or draw', 'Leeds United to win'. Full team names, no
    last-word shortening (which made 'DNB · City' ambiguous)."""
    text = str(label or "").strip()
    if not text:
        return text
    home = str(match.home_team) if match is not None else ""
    away = str(match.away_team) if match is not None else ""

    m = re.match(r"^(Over|Under)\s+([\d.]+)\s+Goals$", text, re.I)
    if m:
        return f"{m.group(1).title()} {m.group(2)} goals"
    m = re.match(r"^Corners\s+(Over|Under)\s+([\d.]+)$", text, re.I)
    if m:
        return f"{m.group(1).title()} {m.group(2)} corners"
    m = re.match(r"^BTTS:\s*(Yes|No)$", text, re.I)
    if m:
        return f"Both teams to score: {m.group(1).title()}"
    m = re.match(r"^Draw No Bet:\s*(.+)$", text, re.I)
    if m:
        return f"Draw no bet: {m.group(1).strip()}"
    m = re.match(r"^Double Chance:\s*(.+?)\s+or\s+Draw$", text, re.I)
    if m:
        return f"{m.group(1).strip()} or draw"
    m = re.match(r"^Double Chance:\s*(.+?)\s+or\s+(.+)$", text, re.I)
    if m:
        return f"{m.group(1).strip()} or {m.group(2).strip()}"
    if text.lower() == "home win":
        return f"{home} to win" if home else "Home win"
    if text.lower() == "away win":
        return f"{away} to win" if away else "Away win"
    return text


@register.filter
def team_initials(team):
    """Badge text for the fixture cards (used when no crest image loads)."""
    return badge_code(getattr(team, "name", team))


@register.filter
def odds2(value):
    """Decimal odds always with two decimals: 1.10, 1.30, 1.29. A missing value
    renders as an em dash. Fixes the 1.1 / 1.3 vs 1.29 mismatch on the cards."""
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "\u2014"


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
    "mozzart": "https://record.mozzartaffiliates.com/_tmfJx4j5s0VPLtADCBD7VGNd7ZgqdRLk/1/",
}


@register.filter
def abs_int(value):
    return abs(int(value))


@lru_cache(maxsize=None)
def _file_version(path):
    try:
        return hashlib.md5((settings.BASE_DIR / "predictions" / "static" / path).read_bytes()).hexdigest()[:10]
    except OSError:
        return "0"


@register.simple_tag
def static_v(path):
    """Static URL that changes when the file does, so no browser keeps using an
    old stylesheet or script after a deploy."""
    return f"{_static(path)}?v={_file_version(path)}"


@register.simple_tag
def aff_url(name):
    return AFFILIATE_LINKS[name]


@register.filter
def hits(items):
    """Number of graded wins in a list of predictions (was_hit is True)."""
    return sum(1 for p in items if getattr(p, "was_hit", None) is True)


@register.filter
def losses(items):
    return sum(1 for p in items if getattr(p, "was_hit", None) is False)
