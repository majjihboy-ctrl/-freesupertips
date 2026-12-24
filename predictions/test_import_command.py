"""Regression tests for the daily import command.

A function-local `from django.utils import timezone` inside
Command.handle() made `timezone` a local name for the whole function, so
the very first use (`timezone.localtime()`) raised UnboundLocalError and the
daily cron failed before it imported anything -- leaving the site with no
new tips and no new results.
"""
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from predictions.models import Prediction
from predictions.test_utils import freeze_clock


class FakeResp:
    status_code = 200

    def json(self):
        return {"results": [], "next": None}


class FakeSession:
    def __init__(self):
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        return FakeResp()


@override_settings(BZZOIRO_API_KEY="test-key")
class ImportCommandTests(TestCase):
    def test_handle_runs_end_to_end_with_an_empty_api(self):
        out, err = StringIO(), StringIO()
        with mock.patch("requests.Session", FakeSession):
            call_command("import_bzzoiro", stdout=out, stderr=err)
        self.assertEqual(err.getvalue().strip(), "")

    def test_missing_api_key_reports_error_instead_of_crashing(self):
        out, err = StringIO(), StringIO()
        with override_settings(BZZOIRO_API_KEY=""):
            call_command("import_bzzoiro", stdout=out, stderr=err)
        self.assertIn("BZZOIRO_API_KEY", err.getvalue())


@override_settings(BZZOIRO_API_KEY="test-key")
class LockedPickImportTests(TestCase):
    """A model refresh must not rewrite a pick locked for match day."""

    def setUp(self):
        cache.clear()
        freeze_clock(self)
        self.kickoff = timezone.now() + timedelta(hours=5)

    def run_import(self, over, under):
        row = {"event": {"id": 1, "league_id": 2, "league_name": "L", "home_team_id": 3, "away_team_id": 4,
                         "home_team": "Alpha", "away_team": "Beta", "status": "notstarted",
                         "event_date": self.kickoff.isoformat()},
               "markets": {"over_under": {"prob_over_25": over, "prob_under_25": under}}}

        class Resp(FakeResp):
            def json(resp):
                return {"results": [row], "next": None}

        class Session(FakeSession):
            def get(s, url, params=None, timeout=None):
                return Resp() if url.endswith("/predictions/") else FakeResp()

        with mock.patch("requests.Session", Session):
            call_command("import_bzzoiro", stdout=StringIO(), stderr=StringIO())
        return Prediction.all_objects.get()

    def test_locked_pick_is_not_rewritten(self):
        first = self.run_import(85, 15)
        self.assertIsNotNone(first.locked_at)
        second = self.run_import(10, 90)
        self.assertEqual((second.prediction, second.confidence), (first.prediction, first.confidence))
