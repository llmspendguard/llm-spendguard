"""Deadline-aborted lane probes must not replace real cached measurements."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-lane-deadline-cache-")

from unittest.mock import Mock, patch

from _private_module_time import private_module_time
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from concurrent import futures
import threading
import time
from spendguard.platform import lanes

LANE_FAILURE = "fixture probe timeout detail"
LANE_DEADLINE_REASON = "overall deadline exceeded"
LANE_TEST_CLOCK_START = 0.0
LANE_TEST_CLOCK_DEADLINE = 1.0


def test_completed_deadline_probe_preserves_cached_success():
    lane = "deadline-cache-fixture"
    lanes._record_probe(lane, True)
    previous = lanes._last_probe_ok(lane)
    aborted = {"lane": lane, "ok": False, "error": "overall deadline exceeded",
               "timed_out": True, "timeout_clipped": True, "latency_s": 0.0}
    with patch.object(lanes, "_lane_mods", return_value={lane: object()}), \
         patch.object(lanes, "_lane_probe_scheduling_facts", return_value={"workers": 1}), \
         patch.object(lanes, "lanes_status", return_value={"lanes": [{"lane": lane, "enabled": True}]}), \
         patch.object(lanes, "_scheduled_lane_probe", return_value=aborted):
        assert lanes.probe() == [aborted]
    assert lanes._last_probe_ok(lane) == previous


def test_clipped_lane_timeout_records_probe_cause_before_deadline():
    reasons = []
    row = {"lane": "fixture", "ok": False, "error": LANE_FAILURE, "timed_out": True}
    with patch.object(lanes, "_run_lane_probe", return_value=row), \
         patch.object(lanes, "time", private_module_time(lanes, monotonic=Mock(side_effect=[0.0, 2.0]))):
        result = lanes._scheduled_lane_probe("fixture", object(), 10, 1, record_reason=reasons.append)
    assert result["error"] == LANE_DEADLINE_REASON
    assert reasons == [LANE_FAILURE, LANE_DEADLINE_REASON]


def test_lane_failure_is_shared_before_probe_collection_blocks():
    reasons = []
    started = threading.Event()
    release = threading.Event()
    collection_ready = threading.Event()
    worker_finished = threading.Event()
    lane = "fixture"
    real_wait = futures.wait

    def blocking_record(reason):
        reasons.append(reason)
        if reason == LANE_FAILURE:
            started.set()
            collection_ready.set()
            assert release.wait(scaled_test_hang_guard_seconds())

    def wait_for_lane_failure_or_completion(pending, timeout=None):
        # Simulate deadline expiry only once the failure is shared; completion also
        # wakes collection so a missing observation fails the assertions.
        for future in pending:
            future.add_done_callback(lambda _future: (worker_finished.set(), collection_ready.set()))
        assert collection_ready.wait(scaled_test_hang_guard_seconds())
        return real_wait(pending, timeout=0)

    class FailedProbe:
        def run_prompt(self, *_args, **_kwargs):
            return {"error": LANE_FAILURE}

    try:
        with patch.object(lanes, "_lane_mods", return_value={lane: FailedProbe()}), \
             patch.object(lanes, "_lane_probe_scheduling_facts", return_value={"workers": 1}), \
             patch.object(lanes, "lanes_status", return_value={"lanes": [{"lane": lane, "enabled": True}]}), \
             patch.object(lanes, "time") as clock, \
             patch.object(futures, "wait", side_effect=wait_for_lane_failure_or_completion):
            clock.monotonic.return_value = LANE_TEST_CLOCK_START
            result = lanes.probe(deadline=LANE_TEST_CLOCK_DEADLINE, record_reason=blocking_record)
            assert started.is_set()
            assert result[0]["error"] == LANE_DEADLINE_REASON
            assert reasons == [LANE_FAILURE, LANE_DEADLINE_REASON]
    finally:
        release.set()
        assert worker_finished.wait(scaled_test_hang_guard_seconds())


def test_lane_configuration_failure_is_shared_before_probe_runs():
    reasons = []

    def observe_probe(*_args):
        assert reasons == ["configured lane timeouts ignored: expected an object, got 'invalid'"]
        return {"ok": True}

    with patch.object(lanes.config, "_cfg_get", return_value="invalid"), \
         patch.object(lanes, "_run_lane_probe", side_effect=observe_probe):
        lanes._scheduled_lane_probe("fixture", object(), 10, None, record_reason=reasons.append)


def test_caught_lane_exception_is_shared_before_latency_measurement():
    reasons = []
    entered = threading.Event()
    probe_failed = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    real_monotonic = time.monotonic
    worker = None

    class FailedLane:
        def run_prompt(self, *_args, **_kwargs):
            probe_failed.set()
            raise RuntimeError(LANE_FAILURE)

    def delayed_clock():
        if threading.current_thread() is not worker:
            return real_monotonic()
        if probe_failed.is_set():
            entered.set()
            assert release.wait(scaled_test_hang_guard_seconds())
        return real_monotonic()

    def run_lane_worker():
        try:
            lanes._scheduled_lane_probe("fixture", FailedLane(), 10, None, record_reason=reasons.append)
        finally:
            finished.set()

    try:
        with patch.object(lanes, "time") as clock:
            clock.monotonic.side_effect = delayed_clock
            worker = threading.Thread(target=run_lane_worker)
            worker.start()
            assert entered.wait(scaled_test_hang_guard_seconds())
            assert reasons == [f"RuntimeError: {LANE_FAILURE}"], reasons
    finally:
        release.set()
        assert finished.wait(scaled_test_hang_guard_seconds())
        worker.join(scaled_test_hang_guard_seconds())
        assert not worker.is_alive()


if __name__ == "__main__":
    test_completed_deadline_probe_preserves_cached_success()
    test_clipped_lane_timeout_records_probe_cause_before_deadline()
    test_lane_failure_is_shared_before_probe_collection_blocks()
    test_lane_configuration_failure_is_shared_before_probe_runs()
    test_caught_lane_exception_is_shared_before_latency_measurement()
