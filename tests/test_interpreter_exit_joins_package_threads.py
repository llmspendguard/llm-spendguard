"""Package-started threads must be stopped and joined before the interpreter finalizes.

A daemon thread still waking from a timed wait during Py_FinalizeEx touches
interpreter state that is already freed (segfault at a small fixed address). The
child probe runs the doctor startup-gate flow and reports, from an exit hook that
runs after every package hook, the threads still alive; none may be package-started.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-interpreter-exit-joins-package-threads-")

import os
import subprocess
import sys
from pathlib import Path

from _runner_budget_calibration import measure_isolated_runner_budget_scale

_, runner_budget_scale = measure_isolated_runner_budget_scale()

REPO_ROOT = Path(__file__).resolve().parent.parent
EXIT_THREAD_PROBE_CHILD = Path(__file__).with_name("_interpreter_exit_thread_probe_child.py")
EXIT_THREAD_PROBE_SENTINEL = "EXIT-THREAD-PROBE-COMPLETE"
EXIT_THREAD_ALIVE_REPORT_PREFIX = "ALIVE-THREAD "
# Watchdog only: the verdict comes from the child's exit-hook report, never from timing.
EXIT_THREAD_CHILD_WATCHDOG_S = 120
PACKAGE_THREAD_NAME_PREFIX = "spendguard"
PACKAGE_SOURCE_DIRECTORY_MARKER = f"{os.sep}spendguard{os.sep}"


def test_interpreter_exit_joins_package_threads():
    environment = dict(os.environ)
    python_path = [str(REPO_ROOT / "src"), str(REPO_ROOT / "tests")]
    if environment.get("PYTHONPATH"):
        python_path.append(environment["PYTHONPATH"])
    environment["PYTHONPATH"] = os.pathsep.join(python_path)
    try:
        completed = subprocess.run(
            [sys.executable, str(EXIT_THREAD_PROBE_CHILD)],
            cwd=REPO_ROOT, env=environment, capture_output=True, text=True,
            timeout=EXIT_THREAD_CHILD_WATCHDOG_S * runner_budget_scale)
    except subprocess.TimeoutExpired as error:
        raise AssertionError("exit-thread probe child exceeded its watchdog") from error
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    assert EXIT_THREAD_PROBE_SENTINEL in completed.stderr, completed.stderr
    alive_reports = [line for line in completed.stderr.splitlines()
                     if line.startswith(EXIT_THREAD_ALIVE_REPORT_PREFIX)]
    package_threads = [line for line in alive_reports
                       if f"name='{PACKAGE_THREAD_NAME_PREFIX}" in line
                       or PACKAGE_SOURCE_DIRECTORY_MARKER in line]
    assert not package_threads, (package_threads, completed.stderr)


if __name__ == "__main__":
    test_interpreter_exit_joins_package_threads()
    print("[OK] interpreter exit joins package-started threads")
