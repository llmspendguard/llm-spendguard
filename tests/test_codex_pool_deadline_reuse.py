"""Regression coverage for exclusive Codex pool worker recovery decisions."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-pool-deadline-reuse-")
import contextvars
import threading
import time
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard import codex_daemon, config
from spendguard.manage.token_operations.dispatch import DispatchTimeout
from spendguard.manage.token_operations import lane_recovery
from spendguard.generate.execution import adapters, codex_exec, execution_accessors
from spendguard.manage.token_operations import token_operations_accessors

_TEST_IDLE_S = 0.2
_TEST_DEADLINE_S = 0.03
_TEST_PROMPT = "pool deadline fixture"
_TEST_ADMISSION_BUDGET_S = 8.0
_TEST_EXECUTION_BUDGET_S = 2.0
_TEST_WAIT_S = 3.0
_TEST_BACKGROUND_SLEEP_S = 0.001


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
        admission_callback = kwargs.get("admission_callback")
        if admission_callback is not None:
            admission_callback()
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
    checkin_started = threading.Event()
    checkin_or_finished = threading.Event()
    allow_checkin = threading.Event()
    recovery_finished = threading.Event()
    worker = PoolDeadlineFixtureWorker({"text": "ok", "error": None}, gate)
    pool, admission = _deadline_fixture_pool(worker)
    checkin = pool._pool_checkin_worker
    finish_expired_lease = pool._pool_finish_expired_lease

    def delayed_deadline_checkin(returned_worker):
        checkin_started.set()
        checkin_or_finished.set()
        allow_checkin.wait()
        checkin(returned_worker)

    def observe_deadline_lease_finish(*args):
        try:
            finish_expired_lease(*args)
        finally:
            recovery_finished.set()
            checkin_or_finished.set()

    try:
        with patch.object(config, "codex_daemon_admission_settings", return_value=admission), \
                patch.object(pool, "_pool_start_recovery") as recovery, \
                patch.object(pool, "_pool_checkin_worker", side_effect=delayed_deadline_checkin), \
                patch.object(pool, "_pool_finish_expired_lease", side_effect=observe_deadline_lease_finish):
            result = pool.pool_run_warm(_TEST_PROMPT, timeout=_TEST_DEADLINE_S)
            assert result["error"] == "codex caller deadline expired"
            assert not pool._idle_workers
            gate.set()
            checkin_or_finished.wait()
            assert checkin_started.is_set()
            assert not pool._idle_workers
            allow_checkin.set()
            recovery_finished.wait()
            with pool._pool_lock:
                assert worker in pool._idle_workers
            recovery.assert_not_called()
    finally:
        gate.set()
        allow_checkin.set()


def test_pool_model_error_does_not_recycle_responsive_worker():
    worker = PoolDeadlineFixtureWorker({"text": None, "error": "model failure"})
    pool, admission = _deadline_fixture_pool(worker)
    with patch.object(config, "codex_daemon_admission_settings", return_value=admission), \
            patch.object(pool, "_pool_start_recovery") as recovery:
        assert pool.pool_run_warm(_TEST_PROMPT)["error"] == "model failure"
        assert pool._idle_workers == [worker]
        recovery.assert_not_called()


def test_pool_fan_execution_budget_begins_after_admission():
    worker = PoolDeadlineFixtureWorker({"text": "ok", "error": None})
    pool, admission = _deadline_fixture_pool(worker)
    now = [0.0]
    admitted = []
    def acquire_after_wait(timeout):
        assert timeout == _TEST_ADMISSION_BUDGET_S
        now[0] += _TEST_WAIT_S
    with patch.object(config, "codex_daemon_admission_settings", return_value=admission), \
            patch.object(codex_daemon, "time", private_module_time(codex_daemon, monotonic=lambda: now[0])), \
            patch.object(pool, "_slots", Mock(acquire=Mock(side_effect=acquire_after_wait))), \
            patch.object(worker, "run_warm", wraps=worker.run_warm) as run:
        result = pool.pool_run_warm(_TEST_PROMPT, timeout=_TEST_EXECUTION_BUDGET_S,
                                    recycle_on_timeout=False, admission_timeout=_TEST_ADMISSION_BUDGET_S,
                                    admission_callback=lambda: admitted.append(now[0]))
    assert result["text"] == "ok"
    assert admitted == [_TEST_WAIT_S]
    assert run.call_args.kwargs["timeout"] == _TEST_EXECUTION_BUDGET_S


def test_pool_fan_never_admitted_has_named_reason():
    worker = PoolDeadlineFixtureWorker({"text": "ok", "error": None})
    pool, admission = _deadline_fixture_pool(worker)
    admitted = Mock()
    slots = Mock(acquire=Mock(side_effect=DispatchTimeout("fixture admission expired")))
    with patch.object(config, "codex_daemon_admission_settings", return_value=admission), \
            patch.object(pool, "_slots", slots):
        result = pool.pool_run_warm(_TEST_PROMPT, timeout=_TEST_EXECUTION_BUDGET_S,
                                    admission_timeout=_TEST_ADMISSION_BUDGET_S, admission_callback=admitted)
    assert result["reason"] == "dispatch_saturated"
    admitted.assert_not_called()


def test_pool_expired_admission_never_acquires_idle_worker():
    worker = PoolDeadlineFixtureWorker({"text": "unexpected", "error": None})
    pool, admission = _deadline_fixture_pool(worker)
    admitted = Mock()
    slots = Mock()
    with patch.object(config, "codex_daemon_admission_settings", return_value=admission), \
            patch.object(codex_daemon, "time", private_module_time(
                    codex_daemon, monotonic=Mock(return_value=_TEST_WAIT_S))), \
            patch.object(pool, "_slots", slots), \
            patch.object(worker, "run_warm", wraps=worker.run_warm) as run:
        result = pool.pool_run_warm(_TEST_PROMPT, admission_timeout=0.0,
                                    admission_callback=admitted)
    assert result.get("reason") == "dispatch_saturated"
    slots.acquire.assert_not_called()
    admitted.assert_not_called()
    run.assert_not_called()


def test_fan_admission_timeout_does_not_retry_lane():
    reply = {"error": "admission expired", "reason": "dispatch_saturated"}

    def invoke_with_background_sleep():
        background = threading.Thread(target=time.sleep, args=(_TEST_BACKGROUND_SLEEP_S,))
        background.start()
        background.join()
        return reply

    invoke = Mock(side_effect=invoke_with_background_sleep)
    retry_clock = Mock(wraps=time)
    with patch.object(lane_recovery, "time", retry_clock):
        result = lane_recovery.retry_free_lane(invoke, lane_recovery.LaneRecoveryProof("fixture"))
    sleep = retry_clock.sleep
    assert result["reason"] == "dispatch_saturated"
    invoke.assert_called_once_with()
    sleep.assert_not_called()


def test_codex_exec_forwards_fan_admission_and_reason():
    admission_context = contextvars.ContextVar("fixture_admission", default=None)
    callback = Mock()
    deadlines = object()
    admission_context.set((_TEST_ADMISSION_BUDGET_S, callback, deadlines))
    reply = {"error": "admission expired", "reason": "dispatch_saturated"}
    with patch.object(execution_accessors, "bulk_fan_admission_context", admission_context, create=True), \
            patch.object(codex_exec, "_daemon_enabled", return_value=True), \
            patch.object(token_operations_accessors, "resolve_run_warm", return_value=reply) as run:
        result = codex_exec._run_prompt_in_cwd(_TEST_PROMPT)
    assert result["reason"] == "dispatch_saturated"
    assert run.call_args.kwargs["admission_deadline"] == _TEST_ADMISSION_BUDGET_S
    assert run.call_args.kwargs["admission_callback"] is callback
    assert run.call_args.kwargs["task_deadlines"] is deadlines


def test_adapter_preserves_fan_admission_timeout():
    lane = Mock(TIMEOUT_S=10, MIN_TIMEOUT_S=1)
    reply = {"error": "admission expired", "reason": "dispatch_saturated"}
    with patch.object(adapters, "_lane_for", return_value=("codex", lane)), \
            patch.object(lane_recovery, "retry_free_lane", return_value=reply), \
            patch.object(adapters, "_authoritative_lane_auth_status", return_value={}):
        result = adapters._call_once("openai:fixture", _TEST_PROMPT, max_tokens=len(_TEST_PROMPT),
                                     no_metered_fallback=True)
    assert result["reason"] == "dispatch_saturated"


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
                          test_pool_fan_execution_budget_begins_after_admission,
                          test_pool_fan_never_admitted_has_named_reason,
                          test_pool_expired_admission_never_acquires_idle_worker,
                          test_fan_admission_timeout_does_not_retry_lane,
                          test_codex_exec_forwards_fan_admission_and_reason,
                          test_adapter_preserves_fan_admission_timeout,
                          test_pool_lifecycle_status_counts_and_bounds_events):
        deadline_test()
        print("PASS", deadline_test.__name__)
