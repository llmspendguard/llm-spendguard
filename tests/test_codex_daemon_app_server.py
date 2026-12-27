
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-daemon-app-server-")
#!/usr/bin/env python3
import os
from unittest.mock import patch
import pathlib
import threading
import time
from _private_module_time import private_module_time
from _script_checks import collect_daemon_concurrent_turns, collect_daemon_dead_pipe_waiters

from spendguard import config  # noqa: E402
from spendguard import codex_daemon
from spendguard.manage.routing import FanAdmissionClock


FAKE = pathlib.Path(__file__).with_name("fake_codex_app_server.py").resolve()
FIXTURE_RATE_LIMIT_USED_PERCENT = 12
ADMISSION_SETUP_DEADLINE_S = 0.05
ADMISSION_SETUP_WAIT_S = 30
ADMISSION_EXECUTION_BUDGET_FACTOR = 2
DEAD_PIPE_EXECUTION_BUDGET_S = 0.2
DEAD_PIPE_EXPIRY_FACTOR = 2
POOL_SHUTDOWN_EXPIRED_BUDGET_S = 0


def new_daemon():
    os.environ["SPENDGUARD_CODEX_BIN"] = str(FAKE)
    return codex_daemon._CodexDaemon()


@patch.dict(os.environ)
def test_agent_message():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    try:
        result = daemon.run_warm("hello", model="openai:test", reasoning="minimal")
        assert result["text"] == "reply:hello" and result["thread"] == "thread-1" and result["error"] is None, result
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_concurrent_turns_are_demultiplexed():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    results = collect_daemon_concurrent_turns(new_daemon, ("first", "second"), timeout=ADMISSION_SETUP_WAIT_S)
    assert [result["text"] for result in results] == ["reply:first", "reply:second"], results
    assert results[0]["thread"] != results[1]["thread"], results


@patch.dict(os.environ)
def test_codex_failed_turn_is_error():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    try:
        result = daemon.run_warm("fail")
        assert result["text"] is None, result
        assert result["error"], result
        assert result["tool_error"] is True, result
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_real_notifications_racing_before_turn_response_are_replayed():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    try:
        result = daemon.run_warm("race")
        assert result["text"] == "reply:race" and result["thread"] == "thread-1" and result["error"] is None, result
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_dead_pipe_wakes_every_waiter():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    awakened, dead = collect_daemon_dead_pipe_waiters(
        new_daemon, range(10_000, 10_002), process_timeout=5, event_timeout=2)
    assert awakened
    assert dead


@patch.dict(os.environ)
def test_rate_limits_use_correlated_app_server_channel():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    try:
        result = daemon.read_worker_rate_limits(timeout=codex_daemon.RATE_LIMITS_READ_TIMEOUT_S)
        assert result["error"] is None, result
        assert (result["rate_limits"]["rateLimits"]["primary"]["usedPercent"]
                == FIXTURE_RATE_LIMIT_USED_PERCENT), result
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_pool_admission_occurs_after_thread_setup_and_refusal_returns_worker():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    worker = new_daemon()
    pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
    events = []
    original_write = worker._write_rpc

    def observe_admission_setup(process, message, **write_options):
        events.append(message["method"])
        return original_write(process, message, **write_options)

    try:
        assert worker.ensure_running()
        with patch.object(worker, "_write_rpc", side_effect=observe_admission_setup):
            result = pool.run_warm("hello", admission_timeout=ADMISSION_SETUP_WAIT_S,
                                   admission_callback=lambda: events.append("commit") or False,
                                   recycle_on_timeout=False)
        assert result["reason"] == "dispatch_saturated", result
        assert events == ["thread/start", "turn/start", "commit"], events
        assert pool.run_warm("hello", recycle_on_timeout=False)["text"] == "reply:hello"
    finally:
        pool.shutdown()


@patch.dict(os.environ)
def test_pool_setup_stall_expires_without_admission():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    worker = new_daemon()
    pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
    events = []
    clock_offset = [0]
    clock_now = lambda: time.monotonic() + clock_offset[0]

    def stall_admission_setup(process, message, **_write_options):
        events.append(message["method"])
        clock_offset[0] += ADMISSION_SETUP_WAIT_S + ADMISSION_SETUP_DEADLINE_S

    try:
        assert worker.ensure_running()
        with patch.object(codex_daemon, "time", private_module_time(codex_daemon, monotonic=clock_now)), \
             patch.object(worker, "_write_rpc", side_effect=stall_admission_setup):
            result = pool.run_warm("hello", timeout=ADMISSION_SETUP_WAIT_S * ADMISSION_EXECUTION_BUDGET_FACTOR,
                                   admission_timeout=ADMISSION_SETUP_WAIT_S,
                                   admission_callback=lambda: events.append("commit"),
                                   recycle_on_timeout=False)
        assert result["reason"] == "dispatch_saturated", result
        assert events == ["thread/start"], events
        assert pool.run_warm("hello", recycle_on_timeout=False)["text"] == "reply:hello"
    finally:
        pool.shutdown()


@patch.dict(os.environ)
def test_pool_blocked_setup_send_expires_without_late_commit():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    worker = new_daemon()
    pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
    release = threading.Event()
    entered = threading.Event()
    events = []
    clock_offset = [0]
    clock_now = lambda: time.monotonic() + clock_offset[0]

    def block_admission_setup(process, message, **_write_options):
        entered.set()
        clock_offset[0] += ADMISSION_SETUP_WAIT_S + ADMISSION_SETUP_DEADLINE_S
        release.wait(ADMISSION_SETUP_WAIT_S)
        events.append(message["method"])

    try:
        assert worker.ensure_running()
        with patch.object(codex_daemon, "time", private_module_time(codex_daemon, monotonic=clock_now)), \
             patch.object(worker, "_write_rpc", side_effect=block_admission_setup):
            result = pool.run_warm("hello", timeout=ADMISSION_SETUP_WAIT_S * ADMISSION_EXECUTION_BUDGET_FACTOR,
                                   admission_timeout=ADMISSION_SETUP_WAIT_S,
                                   admission_callback=lambda: events.append("commit"))
            assert entered.is_set()
            assert result["reason"] == "dispatch_saturated", result
            release.set()
            with pool._pool_lock:
                assert pool._pool_lock.wait_for(lambda: worker in pool._idle_workers, timeout=ADMISSION_SETUP_WAIT_S)
        assert events == ["thread/start"], events
    finally:
        release.set()
        pool.shutdown()


@patch.dict(os.environ)
def test_pool_admitted_turn_uses_execution_budget_after_setup():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    worker = new_daemon()
    pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
    clock_offset = [0]
    clock_now = lambda: time.monotonic() + clock_offset[0]
    admission = FanAdmissionClock([0], admission_bound=ADMISSION_SETUP_WAIT_S,
                                  execution_bound=ADMISSION_SETUP_WAIT_S * ADMISSION_EXECUTION_BUDGET_FACTOR,
                                  monotonic=clock_now)
    deadlines = admission.task_deadlines(0)
    committed = threading.Event()
    release = threading.Event()
    results = []
    events = []

    def commit_and_hold_turn():
        assert admission.record_fan_admission(0)
        events.append("commit")
        committed.set()
        assert release.wait(ADMISSION_SETUP_WAIT_S * ADMISSION_EXECUTION_BUDGET_FACTOR)
        return True

    def run_admitted_turn():
        results.append(pool.run_warm("first", timeout=ADMISSION_SETUP_WAIT_S * ADMISSION_EXECUTION_BUDGET_FACTOR,
                                     task_deadlines=deadlines, admission_callback=commit_and_hold_turn,
                                     recycle_on_timeout=False))

    original_write = worker._write_rpc

    def observe_admitted_turn(process, message, **write_options):
        events.append(message["method"])
        return original_write(process, message, **write_options)

    try:
        assert worker.ensure_running()
        with patch.object(codex_daemon, "time", private_module_time(codex_daemon, monotonic=clock_now)), \
             patch.object(worker, "_write_rpc", side_effect=observe_admitted_turn):
            caller = threading.Thread(target=run_admitted_turn)
            caller.start()
            assert committed.wait(ADMISSION_SETUP_WAIT_S * ADMISSION_EXECUTION_BUDGET_FACTOR)
            clock_offset[0] = ADMISSION_SETUP_WAIT_S + ADMISSION_SETUP_DEADLINE_S
            assert clock_now() > deadlines.admission_deadline
            assert caller.is_alive()
            release.set()
            caller.join(ADMISSION_SETUP_WAIT_S * ADMISSION_EXECUTION_BUDGET_FACTOR)
        assert not caller.is_alive()
        assert results[0]["text"] == "reply:first", results
        assert events == ["thread/start", "turn/start", "commit"], events
    finally:
        release.set()
        pool.shutdown()


@patch.dict(os.environ)
def test_codex_turn_admission_waits_until_write_is_ready():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    reached_write = threading.Event()
    release_write = threading.Event()
    committed = threading.Event()
    result = {}
    original_write = daemon._write_rpc

    def delay_turn_write(process, message, **options):
        if message["method"] == "turn/start":
            reached_write.set()
            assert release_write.wait(ADMISSION_SETUP_WAIT_S)
        return original_write(process, message, **options)

    def call_with_delayed_write():
        result.update(daemon.run_warm(
            "hello", timeout=ADMISSION_SETUP_WAIT_S,
            admission_deadline=time.monotonic() + ADMISSION_SETUP_WAIT_S,
            admission_callback=lambda: committed.set() or True))

    thread = threading.Thread(target=call_with_delayed_write)
    try:
        assert daemon.ensure_running()
        with patch.object(daemon, "_write_rpc", side_effect=delay_turn_write):
            thread.start()
            assert reached_write.wait(ADMISSION_SETUP_WAIT_S)
            admitted_before_ready = committed.is_set()
            release_write.set()
            thread.join(ADMISSION_SETUP_WAIT_S)
        assert not thread.is_alive()
        assert not admitted_before_ready
        assert committed.is_set()
        assert result["text"] == "reply:hello", result
    finally:
        release_write.set()
        if thread.ident is not None:
            thread.join(ADMISSION_SETUP_WAIT_S)
        daemon.shutdown()


@patch.dict(os.environ)
def test_codex_dead_pipe_retry_cannot_restart_execution_budget():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    turn_attempts = []
    clock_offset = [0]
    clock_now = lambda: time.monotonic() + clock_offset[0]
    original_write = daemon._write_rpc

    def expire_first_turn_write(process, message, **options):
        if message["method"] == "turn/start":
            turn_attempts.append(message["method"])
            if len(turn_attempts) == 1:
                def failed_provider_write(*args):
                    clock_offset[0] += DEAD_PIPE_EXECUTION_BUDGET_S * DEAD_PIPE_EXPIRY_FACTOR
                    raise BrokenPipeError("fixture turn pipe failed")

                admit_write = options.get("admit_write")
                if admit_write is None:
                    failed_provider_write()
                options["admit_write"] = lambda write, fd, pending: admit_write(failed_provider_write, fd, pending)
        return original_write(process, message, **options)

    try:
        assert daemon.ensure_running()
        with patch.object(codex_daemon, "time", private_module_time(codex_daemon, monotonic=clock_now)), \
             patch.object(daemon, "_write_rpc", side_effect=expire_first_turn_write):
            result = daemon.run_warm("hello", timeout=DEAD_PIPE_EXECUTION_BUDGET_S,
                                     admission_deadline=time.monotonic() + ADMISSION_SETUP_WAIT_S,
                                     admission_callback=lambda: True)
        assert result.get("error"), result
        assert len(turn_attempts) == 1, turn_attempts
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_timed_out_codex_turn_write_discards_process():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    original_write = daemon._write_rpc

    def timeout_turn_write(process, message, **options):
        if message["method"] == "turn/start":
            assert options["admit_write"](lambda *_: True, None, None)
            raise TimeoutError("partial write")
        return original_write(process, message, **options)

    try:
        process = daemon.ensure_running()
        with patch.object(daemon, "_write_rpc", side_effect=timeout_turn_write):
            result = daemon.run_warm("hello", timeout=ADMISSION_SETUP_WAIT_S)
        assert result["timed_out"]
        assert process.poll() is not None
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_timed_out_codex_running_turn_discards_process():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    original_write = daemon._write_rpc

    def stall_codex_turn(process, message, **options):
        if message["method"] == "turn/start":
            assert options["admit_write"](lambda *_: True, None, None)
            return
        return original_write(process, message, **options)

    try:
        process = daemon.ensure_running()
        with patch.object(daemon, "_write_rpc", side_effect=stall_codex_turn):
            result = daemon.run_warm("hello", timeout=ADMISSION_SETUP_DEADLINE_S,
                                     admission_deadline=time.monotonic() + ADMISSION_SETUP_WAIT_S)
        assert result["timed_out"]
        assert process.poll() is not None
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_codex_deadline_expiring_after_checkout_reports_saturation():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    pool = codex_daemon._CodexDaemonPool(new_daemon, size=2)
    clock_offset = [0]
    clock_now = lambda: time.monotonic() + clock_offset[0]
    checked_out = []

    class ExpiringIdleWorkers(list):
        def remove(self, worker):
            super().remove(worker)
            checked_out.append(worker)
            clock_offset[0] += ADMISSION_SETUP_WAIT_S + ADMISSION_SETUP_DEADLINE_S

    pool._idle_workers = ExpiringIdleWorkers(pool._idle_workers)
    try:
        with patch.object(codex_daemon, "time", private_module_time(codex_daemon, monotonic=clock_now)):
            result = pool.run_warm("hello", admission_timeout=ADMISSION_SETUP_WAIT_S,
                                   recycle_on_timeout=False)
        assert len(checked_out) == 1, checked_out
        assert result["reason"] == "dispatch_saturated", result
        assert result["error"], result
    finally:
        pool.shutdown()


@patch.dict(os.environ)
def test_codex_admitted_dead_pipe_never_retries_turn():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    original_write = daemon._write_rpc
    turn_attempts = []

    def break_admitted_codex_write(process, message, **options):
        if message["method"] == "turn/start":
            turn_attempts.append(message["method"])
            def failed_write(*_args):
                raise BrokenPipeError("connection lost")
            return options["admit_write"](failed_write, None, None)
        return original_write(process, message, **options)

    try:
        assert daemon.ensure_running()
        with patch.object(daemon, "_write_rpc", side_effect=break_admitted_codex_write):
            result = daemon.run_warm("hello", timeout=ADMISSION_SETUP_WAIT_S)
        assert result["reason"] == "broker_connection_lost_after_admission", result
        assert len(turn_attempts) == 1, turn_attempts
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_codex_pool_admitted_timeout_retires_inflight_process():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    worker = new_daemon()
    workers = iter((worker, new_daemon()))
    pool = codex_daemon._CodexDaemonPool(lambda: next(workers), size=1)
    original_write = worker._write_rpc
    release = threading.Event()

    def stall_admitted_pool_turn(process, message, **options):
        if message["method"] == "turn/start":
            assert options["admit_write"](lambda *_: True, None, None)
            release.wait(ADMISSION_SETUP_WAIT_S * ADMISSION_EXECUTION_BUDGET_FACTOR)
            return
        return original_write(process, message, **options)

    try:
        process = worker.ensure_running()
        with patch.object(worker, "_write_rpc", side_effect=stall_admitted_pool_turn):
            result = pool.run_warm("hello", timeout=ADMISSION_SETUP_DEADLINE_S,
                                   admission_timeout=ADMISSION_SETUP_WAIT_S,
                                   recycle_on_timeout=True)
            assert result["timed_out"], result
            release.set()
            process.wait(timeout=ADMISSION_SETUP_WAIT_S)
            assert process.poll() is not None
    finally:
        release.set()
        pool.shutdown()



def test_pool_shutdown_joins_recovery_after_stop_signal():
    worker = new_daemon()
    pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
    started = threading.Event()

    def stoppable_pool_recovery(_worker, _retire):
        started.set()
        pool._pool_stopping.wait()

    with patch.object(pool, "_pool_recover_worker", side_effect=stoppable_pool_recovery), \
         patch.object(worker, "shutdown"):
        pool._pool_start_recovery(worker)
        recovery = next(iter(pool._pool_recoveries))
        try:
            assert started.wait(ADMISSION_SETUP_WAIT_S)
            with patch.object(recovery, "join", wraps=recovery.join) as join:
                pool.shutdown()
                join.assert_called_once()
            assert not recovery.is_alive()
        finally:
            pool._pool_stopping.set()
            recovery.join(ADMISSION_SETUP_WAIT_S)
            assert not recovery.is_alive()



def test_pool_shutdown_from_recovery_reports_current_thread():
    worker = new_daemon()
    pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
    finished = threading.Event()

    def shutdown_from_pool_recovery(_worker, _retire):
        try:
            pool.shutdown()
        finally:
            finished.set()

    with patch.object(pool, "_pool_recover_worker", side_effect=shutdown_from_pool_recovery), \
         patch.object(worker, "shutdown"), patch.object(config, "warn_once") as warn:
        pool._pool_start_recovery(worker)
        recovery = next(iter(pool._pool_recoveries))
        try:
            assert finished.wait(ADMISSION_SETUP_WAIT_S)
            assert any(recovery.name in str(call) for call in warn.call_args_list), warn.call_args_list
        finally:
            recovery.join(ADMISSION_SETUP_WAIT_S)
            assert not recovery.is_alive()


def test_pool_shutdown_reports_recovery_that_outlives_join_budget():
    worker = new_daemon()
    pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
    started = threading.Event()
    release = threading.Event()

    recover_worker = pool._pool_recover_worker

    def blocked_pool_recovery(recovering_worker, retire):
        recover_worker(recovering_worker, retire)
        started.set()
        release.wait()

    with patch.object(worker, "shutdown"), patch.object(worker, "ensure_running", return_value=object()), \
         patch.object(pool, "_pool_checkin_worker"), \
         patch.object(pool, "_pool_recover_worker", side_effect=blocked_pool_recovery), \
         patch.object(pool, "STARTUP_TIMEOUT_S", POOL_SHUTDOWN_EXPIRED_BUDGET_S), \
         patch.object(config, "warn_once") as warn:
        pool._pool_start_recovery(worker)
        recovery = next(iter(pool._pool_recoveries))
        try:
            assert started.wait(ADMISSION_SETUP_WAIT_S)
            pool.shutdown()
            assert recovery.is_alive()
            assert any(recovery.name in str(call) for call in warn.call_args_list), warn.call_args_list
        finally:
            release.set()
            recovery.join(ADMISSION_SETUP_WAIT_S)
            assert not recovery.is_alive()


if __name__ == "__main__":
    tests = [test_pool_shutdown_from_recovery_reports_current_thread,
             test_pool_shutdown_joins_recovery_after_stop_signal,
             test_pool_shutdown_reports_recovery_that_outlives_join_budget, test_agent_message, test_concurrent_turns_are_demultiplexed,
             test_real_notifications_racing_before_turn_response_are_replayed,
             test_codex_failed_turn_is_error, test_dead_pipe_wakes_every_waiter,
             test_rate_limits_use_correlated_app_server_channel,
             test_pool_admission_occurs_after_thread_setup_and_refusal_returns_worker,
             test_pool_setup_stall_expires_without_admission,
             test_pool_blocked_setup_send_expires_without_late_commit,
             test_pool_admitted_turn_uses_execution_budget_after_setup,
             test_codex_turn_admission_waits_until_write_is_ready,
             test_codex_dead_pipe_retry_cannot_restart_execution_budget,
             test_timed_out_codex_turn_write_discards_process,
             test_timed_out_codex_running_turn_discards_process,
             test_codex_deadline_expiring_after_checkout_reports_saturation,
             test_codex_admitted_dead_pipe_never_retries_turn,
             test_codex_pool_admitted_timeout_retires_inflight_process]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
