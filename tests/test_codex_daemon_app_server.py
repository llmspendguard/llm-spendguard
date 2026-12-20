
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-daemon-app-server-")
#!/usr/bin/env python3
import os
from unittest.mock import patch
import pathlib
import threading
import time
from _script_checks import collect_daemon_concurrent_turns, collect_daemon_dead_pipe_waiters

from spendguard import config  # noqa: E402
from spendguard import codex_daemon


FAKE = pathlib.Path(__file__).with_name("fake_codex_app_server.py").resolve()
FIXTURE_RATE_LIMIT_USED_PERCENT = 12
ADMISSION_SETUP_DEADLINE_S = 0.05
ADMISSION_SETUP_WAIT_S = 5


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
    results = collect_daemon_concurrent_turns(new_daemon, ("first", "second"), timeout=5)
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
        assert events == ["thread/start", "commit"], events
        assert pool.run_warm("hello", recycle_on_timeout=False)["text"] == "reply:hello"
    finally:
        pool.shutdown()


@patch.dict(os.environ)
def test_pool_setup_stall_expires_without_admission():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    worker = new_daemon()
    pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
    events = []

    def stall_admission_setup(process, message, **_write_options):
        events.append(message["method"])
        time.sleep(ADMISSION_SETUP_DEADLINE_S * 2)

    try:
        assert worker.ensure_running()
        with patch.object(worker, "_write_rpc", side_effect=stall_admission_setup):
            result = pool.run_warm("hello", timeout=ADMISSION_SETUP_DEADLINE_S * 4,
                                   admission_timeout=ADMISSION_SETUP_DEADLINE_S,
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

    def block_admission_setup(process, message, **_write_options):
        entered.set()
        release.wait(ADMISSION_SETUP_WAIT_S)
        events.append(message["method"])

    try:
        assert worker.ensure_running()
        with patch.object(worker, "_write_rpc", side_effect=block_admission_setup):
            result = pool.run_warm("hello", timeout=ADMISSION_SETUP_DEADLINE_S * 4,
                                   admission_timeout=ADMISSION_SETUP_DEADLINE_S,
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
    events = []
    original_write = worker._write_rpc

    def observe_admitted_turn(process, message, **write_options):
        events.append(message["method"])
        return original_write(process, message, **write_options)

    try:
        assert worker.ensure_running()
        with patch.object(worker, "_write_rpc", side_effect=observe_admitted_turn):
            result = pool.run_warm("first", timeout=ADMISSION_SETUP_WAIT_S,
                                   admission_timeout=ADMISSION_SETUP_DEADLINE_S,
                                   admission_callback=lambda: events.append("commit") or True)
        assert result["text"] == "reply:first", result
        assert events == ["thread/start", "commit", "turn/start"], events
    finally:
        pool.shutdown()


if __name__ == "__main__":
    tests = [test_agent_message, test_concurrent_turns_are_demultiplexed,
             test_real_notifications_racing_before_turn_response_are_replayed,
             test_codex_failed_turn_is_error, test_dead_pipe_wakes_every_waiter,
             test_rate_limits_use_correlated_app_server_channel,
             test_pool_admission_occurs_after_thread_setup_and_refusal_returns_worker,
             test_pool_setup_stall_expires_without_admission,
             test_pool_blocked_setup_send_expires_without_late_commit,
             test_pool_admitted_turn_uses_execution_budget_after_setup]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
