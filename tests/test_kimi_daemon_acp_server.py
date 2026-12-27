#!/usr/bin/env python3
"""Warm Kimi lane (kimi_daemon) vs a FAKE `kimi acp` ACP server — the JSON-RPC/ACP protocol flow: initialize →
session/new → session/prompt, session/update (agent_message_chunk) demux by sessionId, concurrency, the warm-POOL
property (N prompts, ONE cold-start), a wedged turn that fails only itself, a hard refusal, the no-hang reply to a
server-initiated request, and dead-pipe wakeups. Offline, no real kimi, no model spend.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-kimi-daemon-acp-server-")
import os
from unittest.mock import patch
import sys
import tempfile
import pathlib
import threading
from concurrent.futures import ThreadPoolExecutor
from _script_checks import collect_daemon_concurrent_turns, collect_daemon_dead_pipe_waiters, record_script_check
from _runner_budget_calibration import effective_runner_budget_scale

os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="sg-kacp-"))
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard import config  # noqa: E402
from spendguard import kimi_daemon        # noqa: E402
from spendguard.manage import routing  # noqa: E402

FAKE = pathlib.Path(__file__).with_name("fake_kimi_acp_server.py").resolve()
KIMI_PERMISSION_REPLY_BASE_SECONDS = 6.0
KIMI_PERMISSION_REPLY_SCHEDULER_CUSHION = 10
KIMI_PERMISSION_REPLY_GUARD_SECONDS = KIMI_PERMISSION_REPLY_BASE_SECONDS * KIMI_PERMISSION_REPLY_SCHEDULER_CUSHION
KIMI_TEST_GUARD_SECONDS = 30


def new_daemon(boot_log=None):
    os.environ["SPENDGUARD_KIMI_BIN"] = str(FAKE)
    if boot_log is not None:
        os.environ["FAKE_KIMI_BOOT_LOG"] = str(boot_log)
    else:
        os.environ.pop("FAKE_KIMI_BOOT_LOG", None)
    daemon = kimi_daemon._KimiAcpDaemon()
    daemon._injected_cli_path = str(FAKE)
    return daemon


fails = []




@patch.dict(os.environ)
def test_agent_message():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    try:
        r = daemon.run_warm("hello")
        record_script_check(fails, "basic warm reply, reasoning chunk excluded", r == {"text": "reply:hello", "error": None})
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_concurrent_turns_are_demultiplexed():
    """Both prompts are in flight before replies are collected by session ID."""
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    prompt_count = 2
    prompt_lock = threading.Lock()
    both_prompts_ready = threading.Event()
    release_prompts = threading.Event()
    guard = KIMI_TEST_GUARD_SECONDS * effective_runner_budget_scale()
    seen_sessions = []

    def held_daemon():
        daemon = new_daemon()
        original_write = daemon._write_rpc

        def held_prompt_write(process, request, **kwargs):
            if request.get("method") == "session/prompt":
                with prompt_lock:
                    seen_sessions.append(request["params"]["sessionId"])
                    if len(seen_sessions) == prompt_count:
                        both_prompts_ready.set()
                assert release_prompts.wait(guard), "concurrent prompts were never released"
            return original_write(process, request, **kwargs)

        daemon._write_rpc = held_prompt_write
        return daemon

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            replies = pool.submit(collect_daemon_concurrent_turns, held_daemon,
                                  ("first", "second"), timeout=guard)
            assert both_prompts_ready.wait(guard), "both prompts did not reach the daemon together"
            assert len(set(seen_sessions)) == prompt_count, "concurrent turns shared a session"
            release_prompts.set()
            try:
                results = replies.result(timeout=guard)
            except TimeoutError as error:
                if replies.done():
                    raise
                raise AssertionError("concurrent daemon replies did not finish after prompt release") from error
        finally:
            release_prompts.set()
    record_script_check(fails, "concurrent turns demuxed to their own text",
       sorted(x["text"] for x in results) == ["reply:first", "reply:second"])


@patch.dict(os.environ)
def test_n_prompts_one_cold_start():
    """The warm-POOL guarantee: N independent prompts are served by ONE server boot, not N cold starts."""
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    boot_log = pathlib.Path(tempfile.mkdtemp(prefix="sg-kboot-")) / "boots.txt"
    daemon = new_daemon(boot_log=boot_log)
    try:
        texts = [daemon.run_warm(f"p{i}")["text"] for i in range(4)]
        boots = boot_log.read_text().strip().splitlines() if boot_log.exists() else []
        record_script_check(fails, "all 4 prompts answered", texts == [f"reply:p{i}" for i in range(4)])
        record_script_check(fails, "4 prompts served by exactly ONE cold-start (not 4)", len(boots) == 1)
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_kimi_session_setup_does_not_consume_execution_budget():
    """The prompt execution clock starts after session/new completes."""
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    original_send = daemon._send_request
    original_clock = routing.FanAdmissionClock
    setup_started = threading.Event()
    release_setup = threading.Event()
    observed = []
    guard = KIMI_TEST_GUARD_SECONDS * effective_runner_budget_scale()

    def held_session_setup(*args, **kwargs):
        if args[1] == "session/new":
            setup_started.set()
            assert release_setup.wait(guard), "session setup was never released"
        return original_send(*args, **kwargs)

    def capture_clock(*args, **kwargs):
        clock = original_clock(*args, **kwargs)
        observed.append(clock)
        return clock

    try:
        with patch.object(daemon, "_send_request", side_effect=held_session_setup), \
                patch.object(routing, "FanAdmissionClock", side_effect=capture_clock), \
                ThreadPoolExecutor(max_workers=1) as pool:
            try:
                reply = pool.submit(daemon.run_warm, "slow", timeout=guard)
                assert setup_started.wait(guard), "daemon never began session setup"
                turn_clocks = [clock for clock in observed if clock.execution_bound == guard]
                assert len(turn_clocks) == 1, f"captured {len(turn_clocks)} turn clocks"
                assert turn_clocks[0].task_deadlines(0).execution_deadline is None, \
                    "session setup consumed the prompt execution budget"
                release_setup.set()
                try:
                    result = reply.result(timeout=guard)
                except TimeoutError as error:
                    if reply.done():
                        raise
                    raise AssertionError("daemon reply did not finish after session setup release") from error
            finally:
                release_setup.set()
        assert result["text"] == "reply:slow", result
        assert turn_clocks[0].task_deadlines(0).execution_deadline is not None
    finally:
        release_setup.set()
        daemon.shutdown()


@patch.dict(os.environ)
def test_wedged_turn_fails_only_itself_others_survive():
    """A single wedged turn times out to its OWN error; concurrent healthy turns still complete and the server lives."""
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            wedged = pool.submit(daemon.run_warm, "wedge", None, None, 1)   # (prompt, model, reasoning, timeout=1s)
            ok1 = pool.submit(daemon.run_warm, "alpha")
            ok2 = pool.submit(daemon.run_warm, "beta")
            guard = KIMI_TEST_GUARD_SECONDS * effective_runner_budget_scale()
            w, r1, r2 = wedged.result(timeout=guard), ok1.result(timeout=guard), ok2.result(timeout=guard)
        record_script_check(fails, "the wedged turn fails to its own timeout error (no text)", w["text"] is None and w["error"])
        record_script_check(fails, "the healthy concurrent turns still complete", {r1["text"], r2["text"]} == {"reply:alpha", "reply:beta"})
        record_script_check(fails, "the warm server survived the wedged turn", daemon.running())
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_kimi_refusal_is_tool_error():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    try:
        r = daemon.run_warm("refuse")
        record_script_check(fails, "an ACP refusal stopReason is a hard tool_error, not content",
           r["text"] is None and r["error"] and r.get("tool_error") is True)
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_server_initiated_request_is_declined_not_hung():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    daemon = new_daemon()
    try:
        r = daemon.run_warm("permreq", timeout=KIMI_PERMISSION_REPLY_GUARD_SECONDS)
        record_script_check(fails, "a server→client request is declined so the turn completes (never hangs)", r["text"] == "reply:permreq")
    finally:
        daemon.shutdown()


@patch.dict(os.environ)
def test_dead_pipe_wakes_every_waiter():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    awakened, dead = collect_daemon_dead_pipe_waiters(
        new_daemon, range(10_000, 10_002),
        process_timeout=KIMI_TEST_GUARD_SECONDS * effective_runner_budget_scale(),
        event_timeout=KIMI_TEST_GUARD_SECONDS * effective_runner_budget_scale())
    record_script_check(fails, "every pending waiter is woken on a dead pipe", awakened and dead)


if __name__ == "__main__":
    for test in (test_agent_message, test_concurrent_turns_are_demultiplexed, test_n_prompts_one_cold_start,
                 test_kimi_session_setup_does_not_consume_execution_budget,
                 test_wedged_turn_fails_only_itself_others_survive, test_kimi_refusal_is_tool_error,
                 test_server_initiated_request_is_declined_not_hung, test_dead_pipe_wakes_every_waiter):
        test()
    print(f"\n{'[FAIL]' if fails else 'OK'} test_kimi_daemon_acp_server: {len(fails)} failure(s)")
    sys.exit(1 if fails else 0)
