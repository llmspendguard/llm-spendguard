"""Registration is attempted once despite repeated concurrent public require calls."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gate-registration-once-per-process-")
import concurrent.futures
import os
import shutil
import subprocess
import sys
import tempfile
import threading

THREAD_COUNT = 8
CALLS_PER_THREAD = 3
REGISTRATION_WAIT_SECONDS = 20
REGISTRATION_CHILD_ARGUMENT = "--registration-child"
REGISTRATION_PROCESS_TIMEOUT_SECONDS = REGISTRATION_WAIT_SECONDS * 3
REGISTRATION_GATE_DISABLE_ENVIRONMENT_KEY = "GATE_DISABLE"


def verify_gate_registration_once_per_process():
    home = tempfile.mkdtemp(prefix="spendguard-agent-registration-frequency-")
    os.environ["SPENDGUARD_HOME"] = home
    try:
        from spendguard.manage.admission import gate

        count = 0
        count_lock = threading.Lock()
        barrier = threading.Barrier(THREAD_COUNT)
        other_callers_finished = threading.Event()
        finished = 0
        completion_lock = threading.Lock()
        original_register = gate._register_installing_enforcing_interpreter
        original_armed = gate._enforcement_armed

        def count_registration_attempt():
            nonlocal count
            with count_lock:
                count += 1
            assert other_callers_finished.wait(REGISTRATION_WAIT_SECONDS), "concurrent callers blocked"
            return True

        def call_require_repeatedly():
            nonlocal finished
            barrier.wait(timeout=REGISTRATION_WAIT_SECONDS)
            gate.require()
            with completion_lock:
                finished += 1
                if finished == THREAD_COUNT - 1:
                    other_callers_finished.set()
            for _ in range(CALLS_PER_THREAD - 1):
                gate.require()

        gate._register_installing_enforcing_interpreter = count_registration_attempt
        gate._enforcement_armed = lambda: True
        try:
            # The interpreter hook may already have installed before this test starts.
            if hasattr(gate, "_gate_registration_attempted"):
                gate._gate_registration_attempted = False
            with concurrent.futures.ThreadPoolExecutor(max_workers=THREAD_COUNT) as executor:
                list(executor.map(lambda _: call_require_repeatedly(), range(THREAD_COUNT)))
            assert count == 1, f"expected one registration attempt, observed {count}"
        finally:
            gate._register_installing_enforcing_interpreter = original_register
            gate._enforcement_armed = original_armed
    finally:
        shutil.rmtree(home)


if __name__ == "__main__":
    if REGISTRATION_CHILD_ARGUMENT in sys.argv:
        verify_gate_registration_once_per_process()
    else:
        registration_child_environment = os.environ.copy()
        registration_child_environment.pop(REGISTRATION_GATE_DISABLE_ENVIRONMENT_KEY, None)
        subprocess.run([sys.executable, __file__, REGISTRATION_CHILD_ARGUMENT],
                       timeout=REGISTRATION_PROCESS_TIMEOUT_SECONDS, check=True,
                       env=registration_child_environment)
        print("gate registration frequency: PASS")
