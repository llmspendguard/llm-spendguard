"""Timeouts preserve the blocked child thread's faulthandler traceback."""
import os
from pathlib import Path
import sys
import threading
from unittest.mock import patch

import spendguard
spendguard.require()

STDIN_PROBE_ENV = "SPENDGUARD_STDIN_EOF_PROBE"
STDIN_PROBE_ENABLED = "1"
STDIN_PROBE_TIMEOUT_SECONDS = 3
TIMEOUT_PROBE_ENV = "SPENDGUARD_TIMEOUT_STACK_PROBE"
TIMEOUT_PROBE_ENABLED = "1"
TIMEOUT_PROBE_SECONDS = 3
TIMEOUT_PROBE_SCALE = 1
TIMEOUT_PROBE_READY = "timeout-probe-ready"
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
    block_timeout_probe_on_lock()
else:
    from scripts.test import chunked_suite

    original_popen = chunked_suite.subprocess.Popen

    def launch_ready_timeout_probe(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        assert process.stderr.readline().strip() == TIMEOUT_PROBE_READY
        return process

    with patch.dict(os.environ, {TIMEOUT_PROBE_ENV: TIMEOUT_PROBE_ENABLED}), patch.object(
            chunked_suite, "FILE_BUDGET_S", TIMEOUT_PROBE_SECONDS), patch.object(
            chunked_suite.subprocess, "Popen", side_effect=launch_ready_timeout_probe):
        code, output, error = chunked_suite._run_one(__file__, TIMEOUT_PROBE_SCALE)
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
                chunked_suite, "FILE_BUDGET_S", STDIN_PROBE_TIMEOUT_SECONDS):
            code, output, error = chunked_suite._run_one(__file__, TIMEOUT_PROBE_SCALE)
    finally:
        os.dup2(saved_stdin, 0)
        os.close(saved_stdin)
        os.close(pipe_read)
        os.close(pipe_write)
    assert code == 0, (code, output, error)
    print("PASS: child stdin reaches EOF despite an open parent pipe")
