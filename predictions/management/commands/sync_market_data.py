from django.core.management.base import BaseCommand
from django.utils import timezone

from predictions import bzz_api, market_data
from predictions import multibet_service as mbs
from predictions.models import Match


class Command(BaseCommand):
    help = (
        "Fetch per-match market data from the Bzzoiro API: bookmaker consensus "
        "odds (market-wide sweeps of /odds/, only lines changed since the last "
        "sweep; --full for everything seen in 48h), official closing prices, and "
        "final corner counts so corner multibets can be graded. Then re-check "
        "which tips to hold back and refresh today's multibet snapshot if no game "
        "has kicked off. Time-budgeted so it fits a serverless function."
    )

    def add_arguments(self, parser):
        parser.add_argument("--corners-budget", type=int, default=15, help="Seconds for the corners pass.")
        parser.add_argument("--odds-budget", type=int, default=25, help="Seconds for the odds pass.")
        parser.add_argument("--skip-corners", action="store_true", help="Odds only (the intraday refresh).")
        parser.add_argument("--full", action="store_true", help="Full odds snapshot instead of changes only.")

    def handle(self, *args, **options):
        session = bzz_api.session()
        if session is None:
            self.stderr.write(self.style.ERROR("BZZOIRO_API_KEY is not set."))
            return

        corners = 0
        if not options["skip_corners"] and bzz_api.allow("extra"):
            corners = market_data.sync_corners(session, budget_seconds=options["corners_budget"])
        odds = 0
        if bzz_api.allow("odds"):
            odds = market_data.sync_odds(session, budget_seconds=max(options["odds_budget"], 5),
                                         full=options["full"])
        else:
            self.stdout.write(self.style.WARNING("Odds skipped: keeping the daily request quota for tips."))
        left = bzz_api.remaining()
        self.stdout.write(self.style.SUCCESS(
            f"Corners filled for {corners} match(es); odds updated for {odds} match(es). "
            f"API requests left today: {'unknown' if left is None else left}."
        ))

        # Re-snapshot today's multibets with the fresh prices -- only while
        # nothing has kicked off yet (the snapshot is frozen afterwards).
        try:
            today = timezone.localdate()
            day_start, _end = mbs._day_bounds(today)
            if Match.objects.filter(kickoff__gte=day_start, kickoff__lte=timezone.now()).exists():
                self.stdout.write("Multibet snapshot left as is: today's games already started.")
            else:
                for slug, _label, _market in mbs.TABS:
                    mbs.get_multibets(today, slug)
                self.stdout.write("Multibets re-snapshotted with market prices.")
        except Exception as exc:  # never fail the sync because of this
            self.stdout.write(self.style.WARNING(f"Multibet snapshot skipped: {exc}"))
