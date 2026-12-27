"""Subprocess guards for background registration at interpreter shutdown."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-consumer-registration-exit-")
import os
import atexit
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.generate.execution import adapters
from spendguard.platform import fleet, platform_accessors

REGISTRATION_TEST_DELAY_SECONDS = 0.4
REGISTRATION_TEST_WAIT_SECONDS = 0.3
REGISTRATION_CHILD_WATCHDOG_SECONDS = fleet._CONSUMER_EDITABLE_REFRESH_TIMEOUT_S
REGISTRATION_CHILD_SLOW = "slow"
REGISTRATION_CHILD_HANG = "hang"
REGISTRATION_ABANDONED_MESSAGE = "consumer registration abandoned"
REGISTRATION_BLOCKED_MESSAGE = "registration worker still blocked at exit"


def run_registration_exit_child(mode):
    original = platform_accessors.resolve_register_consumer
    started = threading.Event()

    def delay_registration_for_exit_guard():
        started.set()
        if mode == REGISTRATION_CHILD_HANG:
            threading.Event().wait()
        time.sleep(REGISTRATION_TEST_DELAY_SECONDS)
        original()

    platform_accessors.resolve_register_consumer = delay_registration_for_exit_guard
    if mode == REGISTRATION_CHILD_HANG:
        def report_blocked_registration_at_exit():
            assert any(worker.is_alive() for worker in adapters._consumer_registration_workers)
            print(REGISTRATION_BLOCKED_MESSAGE, file=sys.stderr, flush=True)
        atexit.register(report_blocked_registration_at_exit)
    adapters._call_guarded = lambda *args, **kwargs: {"text": "offline", "error": None}
    if mode == REGISTRATION_CHILD_HANG:
        adapters.CONSUMER_REGISTRATION_EXIT_WAIT_SECONDS = REGISTRATION_TEST_WAIT_SECONDS
    adapters.call("fixture-model", "fixture-prompt")
    assert started.wait(scaled_test_hang_guard_seconds())
    print(os.getpid(), flush=True)


def check_registration_exit_subprocess(mode):
    with tempfile.TemporaryDirectory() as home:
        env = dict(os.environ, SPENDGUARD_HOME=home)
        child = subprocess.run([sys.executable, __file__, mode], env=env, capture_output=True, text=True,
                               timeout=REGISTRATION_CHILD_WATCHDOG_SECONDS)
        assert child.returncode == 0, child.stderr
        if mode == REGISTRATION_CHILD_SLOW:
            pid = int(child.stdout.strip())
            registry = Path(home) / Path(fleet.config.HOME / "fleet.db").name
            assert registry.exists(), "consumer registry was never created"
            with sqlite3.connect(registry) as connection:
                assert connection.execute("SELECT 1 FROM consumers WHERE pid=?", (pid,)).fetchone(), "registration lost"
        else:
            assert REGISTRATION_ABANDONED_MESSAGE in child.stderr, child.stderr
            assert REGISTRATION_BLOCKED_MESSAGE in child.stderr, child.stderr


if __name__ == "__main__":
    if len(sys.argv) > 1:
        run_registration_exit_child(sys.argv[1])
    else:
        for child_mode in (REGISTRATION_CHILD_SLOW, REGISTRATION_CHILD_HANG):
            try:
                check_registration_exit_subprocess(child_mode)
                print(f"[OK] registration exit {child_mode}")
            except AssertionError as exc:
                print(f"[FAIL] registration exit {child_mode}: {exc}")
                raise
