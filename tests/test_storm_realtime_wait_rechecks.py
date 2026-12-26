"""The coordinator keeps waiting when a timeout precedes the current deadline."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-storm-realtime-wait-rechecks-")
import threading
from concurrent.futures import TimeoutError as FutureTimeoutError
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard.manage.token_operations import storm_realtime_wait
from spendguard.manage.token_operations.storm_realtime_wait import await_realtime_attempt


_RECHECK_COMPLETION_WAIT = 3
_RECHECK_CLOCK_NOW = 0
_RECHECK_QUEUE_DEADLINE = 1


class RecheckingRealtimeFuture:
    def __init__(self):
        self.waits = 0

    def result(self, timeout):
        self.waits += 1
        if self.waits < _RECHECK_COMPLETION_WAIT:
            raise FutureTimeoutError()
        return None

    def done(self):
        return False


def verify_realtime_wait_rechecks():
    future = RecheckingRealtimeFuture()
    timed_out = set()
    sequence = object()
    with patch.object(storm_realtime_wait, "time", private_module_time(
            storm_realtime_wait, monotonic=Mock(return_value=_RECHECK_CLOCK_NOW))):
        reroute = await_realtime_attempt(future, threading.Lock(), {}, _RECHECK_QUEUE_DEADLINE, sequence, timed_out)
    assert not reroute
    assert not timed_out
    assert future.waits == _RECHECK_COMPLETION_WAIT


if __name__ == "__main__":
    verify_realtime_wait_rechecks()
    print("PASS: realtime coordinator rechecks the deadline until completion")
