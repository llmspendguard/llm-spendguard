"""Timeouts preserve the blocked child thread's faulthandler traceback."""
import os
from pathlib import Path
import sys
import threading
from unittest.mock import patch

import spendguard
spendguard.require()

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


if os.environ.get(TIMEOUT_PROBE_ENV) == TIMEOUT_PROBE_ENABLED:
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
