"""Timeouts preserve the blocked child thread's faulthandler traceback."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-chunked-timeout-stack-diagnostics-")
import os
from pathlib import Path
import sys
import subprocess
import threading
import signal
from unittest.mock import MagicMock, patch

import spendguard
spendguard.require()

STDIN_PROBE_ENV = "SPENDGUARD_STDIN_EOF_PROBE"
STDIN_PROBE_ENABLED = "1"
STDIN_PROBE_TIMEOUT_SECONDS = 3
TIMEOUT_PROBE_ENV = "SPENDGUARD_TIMEOUT_STACK_PROBE"
TIMEOUT_PROBE_ENABLED = "1"
TIMEOUT_PROBE_SECONDS = 3
TIMEOUT_PROBE_GRACE_SECONDS = 0.1
TIMEOUT_PROBE_SCALE = 1
TIMEOUT_PROBE_READY = "timeout-probe-ready"
DESCENDANT_PROBE_ENV = "SPENDGUARD_DESCENDANT_PIPE_PROBE"
DESCENDANT_PROBE_SLEEP_SECONDS = 60
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))


def block_timeout_probe_on_lock():
    probe_lock = threading.Lock()
    probe_lock.acquire()
    print(TIMEOUT_PROBE_READY, file=sys.stderr, flush=True)
    probe_lock.acquire()


if os.environ.get(STDIN_PROBE_ENV) == STDIN_PROBE_ENABLED:
    assert sys.stdin.read() == ""
elif os.environ.get(TIMEOUT_PROBE_ENV) == TIMEOUT_PROBE_ENABLED:
    if os.environ.get(DESCENDANT_PROBE_ENV):
        subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({DESCENDANT_PROBE_SLEEP_SECONDS})"])
    block_timeout_probe_on_lock()
else:
    from scripts.test import chunked_suite
    from _runner_budget_calibration import measure_isolated_runner_budget_scale

    # Parent role only: the probe children re-import this file and must not spend
    # their own budget on the yardstick. Probe time limits track the measured
    # machine speed so a busy host cannot exceed a fixed cap.
    _, runner_budget_scale = measure_isolated_runner_budget_scale()
    timeout_probe_budget_seconds = TIMEOUT_PROBE_SECONDS * runner_budget_scale
    stdin_probe_budget_seconds = STDIN_PROBE_TIMEOUT_SECONDS * runner_budget_scale
    timeout_probe_grace_seconds = TIMEOUT_PROBE_GRACE_SECONDS * runner_budget_scale

    original_popen = chunked_suite.subprocess.Popen
    ready_probe_processes = []

    def launch_ready_timeout_probe(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        assert process.stderr.readline().strip() == TIMEOUT_PROBE_READY
        ready_probe_processes.append(process)
        return process

    with patch.dict(os.environ, {TIMEOUT_PROBE_ENV: TIMEOUT_PROBE_ENABLED}), patch.object(
            chunked_suite, "FILE_BUDGET_S", timeout_probe_budget_seconds), patch.object(
            chunked_suite.subprocess, "Popen", side_effect=launch_ready_timeout_probe), patch.object(
            chunked_suite, "load_chunked_tiktoken_encodings"):
        code, output, error = chunked_suite._run_one(__file__, TIMEOUT_PROBE_SCALE)
    assert ready_probe_processes[-1].returncode == -signal.SIGKILL
    assert code == 124, (code, output, error)
    assert "block_timeout_probe_on_lock" in error, error
    assert str(Path(__file__).resolve()) in error, error
    assert "pid=" in error and "command=" in error, error
    print("PASS: timeout report includes blocked child frame, pid and command")

    pipe_read, pipe_write = os.pipe()
    saved_stdin = os.dup(0)
    try:
        os.dup2(pipe_read, 0)
        with patch.dict(os.environ, {STDIN_PROBE_ENV: STDIN_PROBE_ENABLED}), patch.object(
                chunked_suite, "FILE_BUDGET_S", stdin_probe_budget_seconds):
            code, output, error = chunked_suite._run_one(__file__, TIMEOUT_PROBE_SCALE)
    finally:
        os.dup2(saved_stdin, 0)
        os.close(saved_stdin)
        os.close(pipe_read)
        os.close(pipe_write)
    assert code == 0, (code, output, error)
    print("PASS: child stdin reaches EOF despite an open parent pipe")

    with patch.dict(os.environ, {TIMEOUT_PROBE_ENV: TIMEOUT_PROBE_ENABLED, DESCENDANT_PROBE_ENV: "1"}), patch.object(
            chunked_suite, "FILE_BUDGET_S", timeout_probe_budget_seconds), patch.object(
            chunked_suite, "TIMEOUT_DUMP_GRACE_S", timeout_probe_grace_seconds), patch.object(
            chunked_suite, "TIMEOUT_KILL_GRACE_S", timeout_probe_grace_seconds), patch.object(
            chunked_suite.subprocess, "Popen", side_effect=launch_ready_timeout_probe), patch.object(
            chunked_suite.os, "killpg", wraps=os.killpg) as kill_process_group:
        code, output, error = chunked_suite._run_one(__file__, TIMEOUT_PROBE_SCALE)
    assert ready_probe_processes[-1].returncode == -signal.SIGKILL
    assert code == 124 and "block_timeout_probe_on_lock" in error, (code, output, error)
    kill_process_group.assert_called_once_with(ready_probe_processes[-1].pid, signal.SIGKILL)
    print("PASS: descendant holding pipes is killed and stack preserved")

    held_process = MagicMock(pid=os.getpid())
    held_process.communicate.side_effect = [
        subprocess.TimeoutExpired("probe", TIMEOUT_PROBE_SECONDS),
        subprocess.TimeoutExpired("probe", chunked_suite.TIMEOUT_DUMP_GRACE_S),
        subprocess.TimeoutExpired("probe", chunked_suite.TIMEOUT_KILL_GRACE_S,
                                  output=b"captured output", stderr=b"captured stack"),
    ]
    with patch.object(chunked_suite.subprocess, "Popen", return_value=held_process), patch.object(
            chunked_suite.os, "killpg"):
        code, output, error = chunked_suite._run_one(__file__, TIMEOUT_PROBE_SCALE)
    assert code == 124 and output == "captured output" and "captured stack" in error
    assert "pipe held by descendant" in error
    assert held_process.stdout.close.called and held_process.stderr.close.called
    print("PASS: second pipe timeout retains output and names descendant")
