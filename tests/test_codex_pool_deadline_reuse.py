"""Regression coverage for exclusive Codex pool worker recovery decisions."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-pool-deadline-reuse-")
import threading
from unittest.mock import patch

from spendguard import codex_daemon, config

_TEST_IDLE_S = 0.2
_TEST_DEADLINE_S = 0.03
_TEST_PROMPT = "pool deadline fixture"


class PoolDeadlineFixtureWorker:
    def __init__(self, reply, gate=None):
        self.reply = reply
        self.gate = gate

    def running(self):
        return True

    def seconds_since_last_activity(self):
        return 0

    def run_warm(self, **kwargs):
        if self.gate:
            self.gate.wait()
        return self.reply


def _deadline_fixture_pool(worker):
    pool_settings = {"size": 1, "isolate_homes": False, "health_interval_s": _TEST_IDLE_S,
                     "respawn_backoff_s": _TEST_IDLE_S}
    admission = {"max_waiters": 0, "recycle_on_timeout": True, "lease_idle_s": _TEST_IDLE_S,
                 "lease_max_s": _TEST_IDLE_S}
    with patch.object(config, "codex_daemon_pool_settings", return_value=pool_settings), \
            patch.object(config, "codex_daemon_admission_settings", return_value=admission):
        return codex_daemon._CodexDaemonPool(lambda: worker, size=1), admission


def test_pool_caller_deadline_preserves_responsive_worker():
    gate = threading.Event()
    worker = PoolDeadlineFixtureWorker({"text": "ok", "error": None}, gate)
    pool, admission = _deadline_fixture_pool(worker)
    try:
        with patch.object(config, "codex_daemon_admission_settings", return_value=admission), \
                patch.object(pool, "_pool_start_recovery") as recovery:
            result = pool.pool_run_warm(_TEST_PROMPT, timeout=_TEST_DEADLINE_S)
            assert result["error"] == "codex caller deadline expired"
            assert not pool._idle_workers
            gate.set()
            with pool._pool_lock:
                assert pool._pool_lock.wait_for(lambda: worker in pool._idle_workers, timeout=_TEST_IDLE_S)
            recovery.assert_not_called()
    finally:
        gate.set()


def test_pool_model_error_does_not_recycle_responsive_worker():
    worker = PoolDeadlineFixtureWorker({"text": None, "error": "model failure"})
    pool, admission = _deadline_fixture_pool(worker)
    with patch.object(config, "codex_daemon_admission_settings", return_value=admission), \
            patch.object(pool, "_pool_start_recovery") as recovery:
        assert pool.pool_run_warm(_TEST_PROMPT)["error"] == "model failure"
        assert pool._idle_workers == [worker]
        recovery.assert_not_called()


def test_pool_lifecycle_status_counts_and_bounds_events():
    worker = PoolDeadlineFixtureWorker({"text": "ok", "error": None})
    pool, _ = _deadline_fixture_pool(worker)
    capacity = codex_daemon._POOL_LIFECYCLE_LOG_CAPACITY
    for _ in range(capacity + 1):
        pool._pool_record_lifecycle("spawn", "fixture", worker)
    status = pool.pool_lifecycle_status()
    assert status["counts"]["spawn"] == capacity + 1
    assert len(status["events"]) == capacity
    assert all(event["timestamp"] and event["reason"] == "fixture" for event in status["events"])


if __name__ == "__main__":
    for deadline_test in (test_pool_caller_deadline_preserves_responsive_worker,
                          test_pool_model_error_does_not_recycle_responsive_worker,
                          test_pool_lifecycle_status_counts_and_bounds_events):
        deadline_test()
        print("PASS", deadline_test.__name__)
