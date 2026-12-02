"""Display order for leagues: the competitions our visitors care about first,
everything else after, alphabetically. Matching is by lower-cased substring of
the league name, first match wins."""

PRIORITY = [
    "champions league", "premier league", "la liga", "serie a", "bundesliga",
    "ligue 1", "europa league", "conference league", "fa cup", "copa del rey",
    "eredivisie", "primeira liga", "africa cup", "afcon", "world cup",
    "euro", "nations league", "kenya", "kpl",
]

# Leagues good enough to headline the live ticker.
TICKER_MAX_PRIORITY = 15


def league_priority(league):
    name = (getattr(league, "name", league) or "").lower()
    for i, token in enumerate(PRIORITY):
        if token in name:
            return i
    return 1000


def league_sort_key(league):
    return (league_priority(league), (league.name or "").lower())
