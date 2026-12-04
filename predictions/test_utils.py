from unittest import mock

from django.utils import timezone


def freeze_clock(testcase, hour=10):
    """Pin timezone.now() to `hour`:00 local today for one test case, so tests
    that schedule matches a few hours ahead do not break when the suite runs
    late in the day (now + 3h would land on tomorrow). Undone automatically."""
    local = timezone.localtime(timezone.now()).replace(hour=hour, minute=0, second=0, microsecond=0)
    patcher = mock.patch("django.utils.timezone.now", return_value=local)
    patcher.start()
    testcase.addCleanup(patcher.stop)
    return local
