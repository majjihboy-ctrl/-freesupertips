"""python manage.py multibet_report --days 90   (same report as /staff/multibet-report/)"""
from django.core.management.base import BaseCommand

from predictions.multibet_backtest import run_report


class Command(BaseCommand):
    help = "Old big-odds multibets against the small ones, on finished matches."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=90)

    def handle(self, *args, **opts):
        for line in run_report(opts["days"]):
            self.stdout.write(line)
