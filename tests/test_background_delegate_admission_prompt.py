"""Background delegate admission refuses without reading process-global stdin."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-background-delegate-admission-prompt-")
import builtins
import os
import sys
import tempfile
import threading
import uuid
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-background-admission-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard.analyze.measurement import guard  # noqa: E402
from spendguard.manage.admission import gate  # noqa: E402
from spendguard.manage.token_operations import execution_journal  # noqa: E402


background_prompt_calls = []
background_worker_errors = []
background_dispatch_identifier = uuid.uuid4().hex


class InteractiveProcessStdin:
    def isatty(self):
        return True


def reject_background_input(*args, **kwargs):
    background_prompt_calls.append((args, kwargs))
    raise AssertionError("background delegate attempted to read stdin")


def exercise_background_admission():
    try:
        with execution_journal.durable_execution_scope(background_dispatch_identifier), \
                patch.object(sys, "stdin", InteractiveProcessStdin()), \
                patch.object(builtins, "input", reject_background_input), \
                patch.object(gate, "_cap", return_value=0.0), \
                patch.object(gate, "_allow", return_value=False), \
                patch.object(gate, "_refuse_metered_active", return_value=False), \
                patch.object(gate, "_calibrate_est", return_value=None), \
                patch.object(gate, "_log"), \
                patch.object(guard, "record_saving"):
            try:
                gate._decide({"provider": "test-provider", "model": "test-model", "requests": 1,
                              "in_tok": 1, "out_tok": 1, "out_basis": "measured", "cost": 1.0})
            except gate.SpendGateRefused:
                return
            raise AssertionError("background admission did not fail closed")
    except Exception as error:
        background_worker_errors.append(error)


background_admission_worker = threading.Thread(target=exercise_background_admission)
background_admission_worker.start()
background_admission_worker.join(timeout=scaled_test_hang_guard_seconds())

assert not background_admission_worker.is_alive(), "background admission worker remained blocked"
assert not background_worker_errors, background_worker_errors
assert not background_prompt_calls, background_prompt_calls
print("1 passed: background delegate admission refuses without reading interactive process stdin")

# A TTY alone must not let a daemon hold the interpreter's stdin lock at exit.
daemon_prompt_entered = threading.Event()
daemon_prompt_release = threading.Event()
daemon_admission_finished = threading.Event()
daemon_admission_outcomes = []


def wait_in_daemon_prompt(*args, **kwargs):
    daemon_prompt_entered.set()
    assert daemon_prompt_release.wait(scaled_test_hang_guard_seconds())
    return "yes"


def exercise_daemon_tty_admission():
    try:
        gate._decide({"provider": "test-provider", "model": "test-model", "requests": 1,
                      "in_tok": 1, "out_tok": 1, "out_basis": "measured", "cost": 1.0})
        daemon_admission_outcomes.append("allowed")
    except gate.SpendGateRefused:
        daemon_admission_outcomes.append("refused_noninteractive")
    finally:
        daemon_admission_finished.set()


with patch.object(sys, "stdin", InteractiveProcessStdin()), \
        patch.object(builtins, "input", wait_in_daemon_prompt), \
        patch.object(gate, "_cap", return_value=0.0), \
        patch.object(gate, "_allow", return_value=False), \
        patch.object(gate, "_refuse_metered_active", return_value=False), \
        patch.object(gate, "_calibrate_est", return_value=None), \
        patch.object(gate, "_log"), \
        patch.object(gate, "_submit_receipt"), \
        patch.object(guard, "record_saving"):
    daemon_admission_worker = threading.Thread(target=exercise_daemon_tty_admission, daemon=True)
    daemon_admission_worker.start()
    assert daemon_admission_finished.wait(scaled_test_hang_guard_seconds())
    daemon_prompt_release.set()
    daemon_admission_worker.join(scaled_test_hang_guard_seconds())
    assert not daemon_admission_worker.is_alive()
    assert not daemon_prompt_entered.is_set(), "daemon entered interactive input"
    assert daemon_admission_outcomes == ["refused_noninteractive"], daemon_admission_outcomes
    with patch.object(builtins, "input", return_value="yes") as main_prompt:
        gate._decide({"provider": "test-provider", "model": "test-model", "requests": 1,
                      "in_tok": 1, "out_tok": 1, "out_basis": "measured", "cost": 1.0})
        assert main_prompt.call_count == 1
print("2 passed: daemon TTY refuses and main-thread TTY prompts")

from spendguard.platform import setup as platform_setup  # noqa: E402

setup_daemon_results = []
setup_daemon_finished = threading.Event()


def exercise_daemon_setup_prompts():
    try:
        setup_daemon_results.append(platform_setup._prompt_yn("test", default=True, eof=False))
        setup_daemon_results.append(platform_setup._chat_caps())
    finally:
        setup_daemon_finished.set()


with patch.object(builtins, "input", side_effect=AssertionError("daemon read stdin")):
    setup_daemon_worker = threading.Thread(target=exercise_daemon_setup_prompts, daemon=True)
    setup_daemon_worker.start()
    assert setup_daemon_finished.wait(scaled_test_hang_guard_seconds())
    setup_daemon_worker.join(scaled_test_hang_guard_seconds())
    assert not setup_daemon_worker.is_alive()
    assert setup_daemon_results == [False, None], setup_daemon_results
print("3 passed: daemon setup uses EOF defaults")
