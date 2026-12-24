import logging
import re
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.core.management.base import BaseCommand
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from predictions.models import League, Team, Match, Prediction
from predictions import pick_engine
from predictions.pick_holds import is_locked

logger = logging.getLogger(__name__)

API_BASE = "https://sports.bzzoiro.com/api/v2"

# Bzzoiro's event.status values -> our Match.STATUS_CHOICES.
# Every status we know is listed explicitly. An unrecognised status must NEVER
# be assumed live: that is what pinned not-yet-played fixtures to the top of
# the home page. See map_status() for how unknown values are handled.
STATUS_MAP = {
    # not started
    "notstarted": "scheduled", "not_started": "scheduled", "upcoming": "scheduled",
    "scheduled": "scheduled", "unresolved": "scheduled", "tbd": "scheduled", "delayed": "scheduled",
    # in play
    "live": "live", "inprogress": "live", "in_progress": "live", "1st_half": "live",
    "2nd_half": "live", "halftime": "live", "half_time": "live", "extra_time": "live",
    "extratime": "live", "penalties": "live", "penalty_shootout": "live", "break": "live",
    # finished
    "finished": "finished", "ended": "finished", "ft": "finished", "aet": "finished",
    "after_extra_time": "finished", "after_penalties": "finished",
    # called off / not a normal result: shown as postponed, never live, never graded
    "postponed": "postponed", "cancelled": "postponed", "canceled": "postponed",
    "abandoned": "postponed", "suspended": "postponed", "interrupted": "postponed",
    "awarded": "postponed", "walkover": "postponed",
}
LIVE_WINDOW = timedelta(hours=4)


def map_status(raw, kickoff, has_score=False, now=None):
    """Map a Bzzoiro status to a Match status.

    Known statuses use STATUS_MAP. An unknown one is resolved from the clock
    instead of being assumed live: future kickoff -> scheduled, kicked off
    within LIVE_WINDOW -> live, older with a score -> finished, else postponed.
    The raw value is logged so STATUS_MAP can be extended.
    """
    key = str(raw or "").strip().lower()
    if key in STATUS_MAP:
        return STATUS_MAP[key]
    logger.warning("Unknown Bzzoiro status %r (kickoff %s)", raw, kickoff)
    now = now or timezone.now()
    if kickoff is None or kickoff > now:
        return "scheduled"
    if now - kickoff <= LIVE_WINDOW:
        return "live"
    return "finished" if has_score else "postponed"


# Called-off matches get no Prediction row. Finished matches DO keep theirs:
# the Predictions page publishes its full hit/miss record, and a missed daily
# import must not leave yesterday's matches without the calls made for them.
SKIP_PREDICTION_STATUSES = {"cancelled"}


def _short_name(name):
    """'Manchester United' -> 'MUN'. Best-effort abbreviation used only
    when first creating a Team row; editable afterwards in admin."""
    letters = re.sub(r"[^A-Za-z ]", "", name).split()
    if not letters:
        return name[:10].upper()
    if len(letters) == 1:
        return letters[0][:10].upper()
    return "".join(w[0] for w in letters)[:10].upper()


def event_parts(event):
    """(event id, league (id, name), home (id, name), away (id, name), kickoff)
    from a fixture row, or None when a piece is missing. League and teams are
    accepted both as flat fields and as nested objects."""
    def part(key):
        value = event.get(key)
        if isinstance(value, dict):
            return value.get("id"), value.get("name")
        return event.get(f"{key}_id"), event.get(f"{key}_name") or value

    kickoff = parse_datetime(str(event.get("event_date") or ""))
    league, home, away = part("league"), part("home_team"), part("away_team")
    if not (event.get("id") and kickoff and all(i and n for i, n in (league, home, away))):
        return None
    return str(event["id"]), league, home, away, kickoff


class Command(BaseCommand):
    help = (
        "Import upcoming fixtures and model predictions from the Bzzoiro API "
        "(sports.bzzoiro.com). Resolves League/Team/Match/Prediction rows in "
        "a handful of bulk queries (not one per row) to stay well under "
        "Vercel's serverless function timeout. Keyed by external_id so "
        "repeated runs (e.g. via Vercel Cron) update in place instead of "
        "duplicating. Also refreshes scores for matches that have since "
        "finished, via a second pass over the /events/ endpoint."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--days", type=int, default=7,
            help="How many days ahead (from today) to import fixtures for. Default 7.",
        )
        parser.add_argument(
            "--days-back", type=int, default=2,
            help="Also import predictions for matches from the last N days (already played), "
                 "so yesterday never ends up empty after a missed run. Default 2.",
        )
        parser.add_argument(
            "--results-days-back", type=int, default=14,
            help="How many days back to check for finished-match scores. Default 14.",
        )

    def _paginated_get(self, session, url, params, quiet=False):
        while url:
            resp = session.get(url, params=params, timeout=20)
            params = None  # only needed on the first request; "next" already has them
            if resp.status_code != 200:
                msg = f"Bzzoiro API returned {resp.status_code} for {url}: {resp.text[:500]}"
                if quiet:  # optional pass: warn, but don't flag the whole run as failed
                    self.stdout.write(self.style.WARNING(msg))
                else:
                    self.stderr.write(self.style.ERROR(msg))
                return
            payload = resp.json()
            yield from payload.get("results", [])
            url = payload.get("next")

    def _resolve_leagues(self, wanted):
        """wanted: {external_id: name}. Returns {external_id: League},
        touching the DB with a small, fixed number of bulk queries
        regardless of how many leagues are involved."""
        result = {}
        ext_ids = [str(k) for k in wanted]

        existing = {l.external_id: l for l in League.objects.filter(external_id__in=ext_ids)}
        result.update(existing)
        to_rename = [l for ext_id, l in existing.items() if wanted.get(ext_id) and l.name != wanted[ext_id]]
        for l in to_rename:
            l.name = wanted[l.external_id]
        if to_rename:
            League.objects.bulk_update(to_rename, ["name"])

        missing_ids = [str(k) for k in wanted if str(k) not in result]
        if not missing_ids:
            return result

        # Adopt existing hand-seeded leagues that share a name but have no
        # external_id yet, instead of creating duplicates.
        names_needed = {wanted[mid] for mid in missing_ids if wanted.get(mid)}
        seeded = {l.name.lower(): l for l in League.objects.filter(name__in=names_needed, external_id__isnull=True)}
        adopted = []
        still_missing = []
        for ext_id in missing_ids:
            name = wanted.get(ext_id) or "Unknown League"
            seeded_league = seeded.pop(name.lower(), None)
            if seeded_league:
                seeded_league.external_id = ext_id
                adopted.append(seeded_league)
                result[ext_id] = seeded_league
            else:
                still_missing.append(ext_id)
        if adopted:
            League.objects.bulk_update(adopted, ["external_id"])

        if still_missing:
            new_objs = [League(external_id=eid, name=wanted.get(eid) or "Unknown League", country="") for eid in still_missing]
            League.objects.bulk_create(new_objs, ignore_conflicts=True)
            # Re-fetch rather than trust bulk_create's returned PKs, since a
            # concurrent run (e.g. a manual trigger overlapping the
            # scheduled cron) could have created the same external_id
            # between our lookup and our insert.
            for l in League.objects.filter(external_id__in=still_missing):
                result[l.external_id] = l

        return result

    def _resolve_teams(self, wanted, league_for_team):
        """wanted: {external_id: name}. league_for_team: {external_id: League}."""
        result = {}
        ext_ids = [str(k) for k in wanted]

        existing = {t.external_id: t for t in Team.objects.filter(external_id__in=ext_ids)}
        result.update(existing)

        missing_ids = [str(k) for k in wanted if str(k) not in result]
        if not missing_ids:
            return result

        names_needed = {wanted[mid] for mid in missing_ids if wanted.get(mid)}
        seeded = {t.name.lower(): t for t in Team.objects.filter(name__in=names_needed, external_id__isnull=True)}
        adopted = []
        still_missing = []
        for ext_id in missing_ids:
            name = wanted.get(ext_id) or "Unknown Team"
            seeded_team = seeded.pop(name.lower(), None)
            if seeded_team:
                seeded_team.external_id = ext_id
                adopted.append(seeded_team)
                result[ext_id] = seeded_team
            else:
                still_missing.append(ext_id)
        if adopted:
            Team.objects.bulk_update(adopted, ["external_id"])

        if still_missing:
            new_objs = [
                Team(external_id=eid, name=wanted.get(eid) or "Unknown Team",
                     short_name=_short_name(wanted.get(eid) or "?"), league=league_for_team[eid])
                for eid in still_missing if eid in league_for_team
            ]
            Team.objects.bulk_create(new_objs, ignore_conflicts=True)
            for t in Team.objects.filter(external_id__in=still_missing):
                result[t.external_id] = t

        return result

    def _add_fixtures_without_model(self, events, today):
        """The forecast feed covers only part of the fixture list. Add the
        other upcoming matches too, so the site lists everything the API has."""
        known = set(Match.objects.filter(
            external_id__in=[str(e["id"]) for e in events if e.get("id")]).values_list("external_id", flat=True))
        rows, unreadable = [], 0
        for event in events:
            if not event.get("id") or str(event["id"]) in known:
                continue
            parts = event_parts(event)
            if parts is None:
                unreadable += 1
            elif timezone.localdate(parts[4]) >= today:
                rows.append((parts, event))
        leagues = self._resolve_leagues({str(p[1][0]): p[1][1] for p, _e in rows}) if rows else {}
        teams = self._resolve_teams(
            {str(t[0]): t[1] for p, _e in rows for t in (p[2], p[3])},
            {str(t[0]): leagues[str(p[1][0])] for p, _e in rows for t in (p[2], p[3]) if str(p[1][0]) in leagues},
        ) if rows else {}
        new = []
        for (eid, league, home, away, kickoff), event in rows:
            trio = leagues.get(str(league[0])), teams.get(str(home[0])), teams.get(str(away[0]))
            if all(trio):
                new.append(Match(external_id=eid, league=trio[0], home_team=trio[1], away_team=trio[2], kickoff=kickoff,
                                 status=map_status(event.get("status"), kickoff, event.get("home_score") is not None)))
        Match.objects.bulk_create(new, ignore_conflicts=True)
        self.stdout.write(f"Matches without model data: {len(new)} added, {unreadable} unreadable.")

    def handle(self, *args, **options):
        api_key = getattr(settings, "BZZOIRO_API_KEY", "")
        if not api_key:
            self.stderr.write(self.style.ERROR(
                "BZZOIRO_API_KEY is not set -- add it as an environment variable."
            ))
            return

        today = timezone.localtime().date()
        date_from = today
        date_to = today + timedelta(days=options["days"])

        from predictions import bzz_api
        session = bzz_api.session()
        if not bzz_api.allow("core"):
            self.stderr.write(self.style.ERROR(
                "Bzzoiro daily request quota is used up; import skipped until it resets (midnight UTC)."))
            return

        rows = list(self._paginated_get(
            session, f"{API_BASE}/predictions/",
            {"date_from": date_from.isoformat(), "date_to": date_to.isoformat(), "limit": 200},
        ))

        # ---- Pass 0: calls already made for matches played in the last N days ----
        days_back = options["days_back"]
        if days_back > 0:
            seen_events = {str((r.get("event") or {}).get("id")) for r in rows}
            history = self._paginated_get(
                session, f"{API_BASE}/predictions/",
                {"date_from": (today - timedelta(days=days_back)).isoformat(), "date_to": today.isoformat(),
                 "upcoming": "false", "limit": 200},
                quiet=True,
            )
            rows.extend(r for r in history if str((r.get("event") or {}).get("id")) not in seen_events)

        # ---- Pass 1: figure out every league/team this batch references ----
        leagues_wanted, teams_wanted, team_league = {}, {}, {}
        for row in rows:
            event = row.get("event") or {}
            if not event.get("id"):
                continue
            leagues_wanted[str(event["league_id"])] = event.get("league_name")
            teams_wanted[str(event["home_team_id"])] = event.get("home_team")
            teams_wanted[str(event["away_team_id"])] = event.get("away_team")
            team_league[str(event["home_team_id"])] = str(event["league_id"])
            team_league[str(event["away_team_id"])] = str(event["league_id"])

        leagues = self._resolve_leagues(leagues_wanted)
        league_for_team = {tid: leagues.get(lid) for tid, lid in team_league.items() if leagues.get(lid)}
        teams = self._resolve_teams(teams_wanted, league_for_team)

        # ---- Pass 2: resolve existing matches, split into create/update ----
        event_ids = [str((row.get("event") or {}).get("id")) for row in rows if (row.get("event") or {}).get("id")]
        existing_matches = {m.external_id: m for m in Match.objects.filter(external_id__in=event_ids)}

        matches_to_create, matches_to_update = [], []
        skipped = 0
        match_by_event_id = {}

        for row in rows:
            event = row.get("event") or {}
            eid = str(event.get("id") or "")
            if not eid:
                skipped += 1
                continue
            league = leagues.get(str(event["league_id"]))
            home_team = teams.get(str(event["home_team_id"]))
            away_team = teams.get(str(event["away_team_id"]))
            if not (league and home_team and away_team):
                skipped += 1
                continue

            kickoff = parse_datetime(event["event_date"])
            status = map_status(event.get("status"), kickoff, event.get("home_score") is not None)

            existing = existing_matches.get(eid)
            if existing:
                existing.league = league
                existing.home_team = home_team
                existing.away_team = away_team
                existing.kickoff = kickoff
                existing.status = status
                matches_to_update.append(existing)
                match_by_event_id[eid] = existing
            else:
                new_match = Match(
                    external_id=eid, league=league, home_team=home_team,
                    away_team=away_team, kickoff=kickoff, status=status,
                )
                matches_to_create.append(new_match)
                match_by_event_id[eid] = new_match

        created_matches = len(matches_to_create)
        updated_matches = len(matches_to_update)
        if matches_to_create:
            Match.objects.bulk_create(matches_to_create, ignore_conflicts=True)
            new_ids = [m.external_id for m in matches_to_create]
            for m in Match.objects.filter(external_id__in=new_ids):
                match_by_event_id[m.external_id] = m
        if matches_to_update:
            Match.objects.bulk_update(matches_to_update, ["league", "home_team", "away_team", "kickoff", "status"])

        # ---- Pass 3: build predictions from the same rows ----
        match_ids = [m.id for m in match_by_event_id.values() if m.id]
        existing_predictions = {
            p.match_id: p for p in Prediction.all_objects.filter(match_id__in=match_ids, source="bzzoiro")
        }

        # Odds-free selection: calibrated probability + information over the
        # everyday hit rate (see predictions/pick_engine.py). Bookmaker prices
        # are never read here.
        calib = pick_engine.load_stats()
        now_ts = timezone.now()

        preds_to_create, preds_to_update = [], []
        for row in rows:
            event = row.get("event") or {}
            eid = str(event.get("id") or "")
            if not eid or eid not in match_by_event_id:
                continue
            if event.get("status") in SKIP_PREDICTION_STATUSES:
                continue

            markets = row.get("markets") or {}
            match = match_by_event_id[eid]
            if not match.id:
                continue
            # A pick is never rewritten once it is locked for match day or the
            # match has kicked off, so visitors keep seeing the same pick and the
            # public record cannot be altered after the fact.
            existing = existing_predictions.get(match.id)
            if existing and (match.kickoff <= now_ts or is_locked(existing, match)):
                continue

            best = pick_engine.choose_pick(
                markets, event.get("home_team", ""), event.get("away_team", ""), calib,
                league=match.league_id if getattr(settings, "PICK_LEAGUE_CALIBRATION", True) else None,
                use_xg=getattr(settings, "PICK_USE_XG", True),
            )
            if best is None:
                continue
            market_type, prediction_text = best["market_type"], best["label"]
            probability = best["probability"]  # calibrated, 0-100

            # Stored confidence is the calibrated probability; "odds" is its fair
            # price (100 / probability), a model number, not a bookmaker price.
            confidence_pct = int(Decimal(str(round(probability, 2))).to_integral_value(ROUND_HALF_UP))
            implied_odds = (Decimal("100") / Decimal(str(round(probability, 2)))).quantize(Decimal("0.01"))

            # All single-match tips are free now -- VIP is exclusively the
            # Accumulator feature, not a tier of individual picks.
            tip_type = "free"

            if existing:
                existing.tip_type = tip_type
                existing.prediction = prediction_text
                existing.odds = implied_odds
                existing.confidence = confidence_pct
                existing.markets = markets
                existing.market_type = market_type
                preds_to_update.append(existing)
            else:
                preds_to_create.append(Prediction(
                    match=match, source="bzzoiro", tip_type=tip_type, prediction=prediction_text,
                    odds=implied_odds, confidence=confidence_pct, markets=markets, market_type=market_type,
                ))

        created_predictions = len(preds_to_create)
        updated_predictions = len(preds_to_update)
        if preds_to_create:
            Prediction.all_objects.bulk_create(preds_to_create, ignore_conflicts=True)
        if preds_to_update:
            Prediction.all_objects.bulk_update(
                preds_to_update, ["tip_type", "prediction", "odds", "confidence", "markets", "market_type"]
            )

        # A pick that changed needs its market price re-stamped (prices that
        # are already stored for the match are reused; no extra API calls).
        try:
            from predictions.market_data import stamp_pick_prices
            stamp_pick_prices([p.match_id for p in preds_to_update] +
                              [p.match_id for p in preds_to_create if p.match_id])
        except Exception as exc:  # pricing must never break the import
            self.stdout.write(self.style.WARNING(f"Pick prices not stamped: {exc}"))
        try:
            from predictions.pick_holds import evaluate_holds
            held, published = evaluate_holds()
            self.stdout.write(f"Upcoming tips: {published} published, {held} held back.")
        except Exception as exc:
            self.stdout.write(self.style.WARNING(f"Tip holds not evaluated: {exc}"))

        # ---- Pass 4: refresh richer per-fixture detail + finished scores ----
        # (/predictions/'s embedded event object doesn't carry H2H, weather,
        # or scores; /events/ does.)
        score_date_from = today - timedelta(days=options["results_days_back"])
        events = list(self._paginated_get(
            session, f"{API_BASE}/events/",
            {"date_from": score_date_from.isoformat(), "date_to": date_to.isoformat(), "limit": 200},
        ))
        try:
            self._add_fixtures_without_model(events, today)
        except Exception as exc:  # the tips and scores must still be saved
            logger.exception("fixtures without model data")
            self.stdout.write(self.style.WARNING(f"Matches without model data not added: {exc}"))
        event_ids2 = [str(e["id"]) for e in events if e.get("id")]
        detail_matches = {m.external_id: m for m in Match.objects.filter(external_id__in=event_ids2)}

        with_model = set(Prediction.all_objects.filter(match__in=list(detail_matches.values()))
                         .values_list("match_id", flat=True))
        to_update_detail = []
        updated_scores = 0
        for event in events:
            eid = str(event.get("id") or "")
            match = detail_matches.get(eid)
            if not match:
                continue
            kickoff = parse_datetime(str(event.get("event_date") or ""))
            if kickoff and match.id not in with_model:
                match.kickoff = kickoff
                match.status = map_status(event.get("status"), kickoff, event.get("home_score") is not None)
            match.head_to_head = event.get("head_to_head")
            match.weather = event.get("weather")
            match.round_label = event.get("round_label") or ""
            match.is_local_derby = bool(event.get("is_local_derby"))
            has_score = event.get("home_score") is not None and event.get("away_score") is not None
            if has_score:
                match.home_score = event["home_score"]
                match.away_score = event["away_score"]
                match.status = map_status(event.get("status"), match.kickoff, True)
                updated_scores += 1
            to_update_detail.append(match)

        if to_update_detail:
            Match.objects.bulk_update(
                to_update_detail,
                ["head_to_head", "weather", "round_label", "is_local_derby", "home_score", "away_score", "status", "kickoff"],
            )

        self.stdout.write(self.style.SUCCESS(
            f"Matches: {created_matches} created, {updated_matches} updated. "
            f"Predictions: {created_predictions} created, {updated_predictions} updated. "
            f"Detail refreshed for {len(to_update_detail)} match(es), "
            f"scores refreshed for {updated_scores} of those. "
            f"Skipped {skipped} rows with no model data."
        ))

        # Save today's multibets (all tabs) now, before kickoffs, so the
        # Multibets page has a stable snapshot to grade against later.
        try:
            from predictions import multibet_service as mbs
            today = timezone.localdate()
            day_start, _day_end = mbs._day_bounds(today)
            # Only snapshot a day that hasn't kicked off yet, otherwise the
            # pool would be just the games still to come.
            if Match.objects.filter(kickoff__gte=day_start, kickoff__lte=timezone.now()).exists():
                self.stdout.write("Multibet snapshot skipped: today's games already started.")
            else:
                for slug, _label, _market in mbs.TABS:
                    mbs.get_multibets(today, slug)
                self.stdout.write("Multibets snapshotted for today.")
        except Exception as exc:  # never fail the import because of this
            self.stdout.write(self.style.WARNING(f"Multibet snapshot skipped: {exc}"))
