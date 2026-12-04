"""python manage.py pick_report --days 240   (same report as /staff/pick-report/)"""
from django.core.management.base import BaseCommand

from predictions import pick_engine as pe
from predictions.pick_backtest import run_report


class Command(BaseCommand):
    help = "Out-of-sample comparison of the old and new pick rules."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=pe.LOOKBACK_DAYS)
        parser.add_argument("--split", type=float, default=0.7)

    def handle(self, *args, **opts):
        for line in run_report(opts["days"], opts["split"]):
            self.stdout.write(line)
