"""Guard the independent storage and hold budgets in free-lane recovery."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-hold-free-recovery-admission-budget-")
import atexit
import os
import pathlib
import random
import sys
import tempfile
import time
from unittest.mock import patch

isolated_home_owner = tempfile.TemporaryDirectory(prefix="sg-hold-admission-")
atexit.register(isolated_home_owner.cleanup)
os.environ["SPENDGUARD_HOME"] = isolated_home_owner.name
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from spendguard import lane_queue  # noqa: E402


HOLD_ADMISSION_GUARD_DEADLINE_S = 0.02
HOLD_ADMISSION_GUARD_DELAY_FACTOR = 2
HOLD_ADMISSION_GUARD_POLL_S = 0.001
HOLD_RETRY_AFTER_S = 0.05
HOLD_RETRY_DEADLINE_S = 0.02


def test_tiny_hold_deadline_does_not_starve_durable_admission():
    original_record_open = lane_queue.record_open

    def record_open_after_storage_delay(intent, task, *, sla_s):
        time.sleep(HOLD_ADMISSION_GUARD_DEADLINE_S * HOLD_ADMISSION_GUARD_DELAY_FACTOR)
        return original_record_open(intent, task, sla_s=sla_s)

    lane_queue.record_open = record_open_after_storage_delay
    try:
        result = lane_queue.hold_free_recovery(
            __name__, __name__, lambda: {"text": "recovered"},
            deadline_s=HOLD_ADMISSION_GUARD_DEADLINE_S,
            poll_s=HOLD_ADMISSION_GUARD_POLL_S,
        )
    finally:
        lane_queue.record_open = original_record_open

    assert result["text"] == "recovered"
    assert result["_free_hold"]["deadline_exhausted"] is False


def test_hold_obeys_retry_after_and_deadline():
    attempts = []

    def unavailable():
        attempts.append(True)
        return {"error": "rate limited", "retry_after_s": HOLD_RETRY_AFTER_S}

    result = lane_queue.hold_free_recovery(
        __name__, __name__, unavailable, deadline_s=HOLD_RETRY_DEADLINE_S,
        poll_s=HOLD_ADMISSION_GUARD_POLL_S,
    )
    assert len(attempts) == 1
    assert result["_free_hold"]["deadline_exhausted"]


def test_hold_without_retry_after_backs_off_within_deadline():
    attempts = []

    def unavailable_without_header():
        attempts.append(True)
        return {"error": "rate limited"}

    with (patch.dict(os.environ, {"SPENDGUARD_LANE_BACKOFF_S": str(HOLD_RETRY_AFTER_S)}),
          patch.object(random, "uniform", side_effect=lambda low, high: high)):
        result = lane_queue.hold_free_recovery(
            __name__, __name__, unavailable_without_header, deadline_s=HOLD_RETRY_DEADLINE_S,
            poll_s=HOLD_ADMISSION_GUARD_POLL_S,
        )
    assert len(attempts) == 1
    assert result["_free_hold"]["deadline_exhausted"]


def test_hold_respects_caller_deadline_during_storage():
    original_record_open = lane_queue.record_open
    attempts = []

    def slow_record_open(intent, task, *, sla_s):
        time.sleep(HOLD_ADMISSION_GUARD_DEADLINE_S * HOLD_ADMISSION_GUARD_DELAY_FACTOR)
        return original_record_open(intent, task, sla_s=sla_s)

    lane_queue.record_open = slow_record_open
    try:
        result = lane_queue.hold_free_recovery(
            __name__, __name__, lambda: attempts.append(True) or {"text": "unexpected"},
            deadline_s=HOLD_ADMISSION_GUARD_DEADLINE_S,
            deadline_at=time.monotonic() + HOLD_ADMISSION_GUARD_DEADLINE_S,
            poll_s=HOLD_ADMISSION_GUARD_POLL_S,
        )
    finally:
        lane_queue.record_open = original_record_open
    assert not attempts
    assert result["_free_hold"]["deadline_exhausted"]


if __name__ == "__main__":
    test_tiny_hold_deadline_does_not_starve_durable_admission()
    test_hold_obeys_retry_after_and_deadline()
    test_hold_without_retry_after_backs_off_within_deadline()
    test_hold_respects_caller_deadline_during_storage()
    print("[OK] tiny hold deadline preserves durable admission")
