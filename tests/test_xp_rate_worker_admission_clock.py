"""The multiprocessing proof must observe the limiter's admission clock."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-rate-worker-clock-")

import json
import sys
import tempfile
from pathlib import Path

from _private_module_time import private_module_time

import _xp_rate_worker as worker

_ADMISSION_TIME = 1000.0
_RETURN_DELAY = 5.0
_TEST_KEY = "worker-admission-clock"
_TEST_COUNT = 1
_TEST_CAP = 1


def test_rate_worker_captures_locked_admission_before_delayed_return(monkeypatch, tmp_path):
    clock_state = {"now": _ADMISSION_TIME}
    output = tmp_path / "admissions.json"
    monkeypatch.setattr(worker, "time", private_module_time(worker, time=lambda: clock_state["now"]))

    def delayed_rate_reservation(key, limits, deadline_s, clock=None):
        assert key == _TEST_KEY
        assert limits == [(1.0, _TEST_CAP, None)]
        (clock or worker.time.time)()
        clock_state["now"] += _RETURN_DELAY

    monkeypatch.setattr(worker.X, "reserve", delayed_rate_reservation)
    monkeypatch.setattr(sys, "argv", [worker.__file__, _TEST_KEY, str(_TEST_COUNT), str(_TEST_CAP), str(output)])
    worker.main()
    assert json.loads(output.read_text()) == [_ADMISSION_TIME]


if __name__ == "__main__":
    from pytest import MonkeyPatch
    with tempfile.TemporaryDirectory() as directory:
        patch = MonkeyPatch()
        try:
            test_rate_worker_captures_locked_admission_before_delayed_return(patch, Path(directory))
        finally:
            patch.undo()
