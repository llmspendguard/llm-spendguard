"""A hung injected realtime callback cannot wedge StormCoalescer's coordinator.

The child process is intentional: the callback blocks forever, so process containment is the only honest cleanup.
Both the in-child faulthandler and the parent subprocess timeout derive from the same realtime horizon exercised by
the coalescer. Removing the bounded ``Future.result`` therefore fails by a bounded watchdog instead of hanging CI.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-storm-coalescer-realtime-callback-deadline-")
import contextlib
import faulthandler
import io
import os
import select
import subprocess
import sys
import threading
import time
from _runner_budget_calibration import effective_runner_budget_scale


REALTIME_HORIZON_S = 0.1
COORDINATOR_RETURN_MULTIPLIER = 4
TRACEBACK_WATCHDOG_MULTIPLIER = 8
SUBPROCESS_WATCHDOG_MULTIPLIER = 20
STARTUP_WATCHDOG_SECONDS = 30
CHILD_MODE_ENV = "SPENDGUARD_STORM_REALTIME_DEADLINE_CHILD"
TEST_PROVIDER = "deadline-test-provider"
EXPECTED_TIMEOUT_COUNT = 1
CHILD_READY_MARKER = "READY"
STARTUP_PROBE_DELAY_S = REALTIME_HORIZON_S * (SUBPROCESS_WATCHDOG_MULTIPLIER + COORDINATOR_RETURN_MULTIPLIER)
STARTUP_PROBE_COORDINATOR_TIMEOUT_S = REALTIME_HORIZON_S * COORDINATOR_RETURN_MULTIPLIER / 2
STARTUP_PROBE_CODE = (
    "import sys, time; time.sleep(float(sys.argv[1])); "
    "print(sys.argv[2], flush=True); print(sys.argv[3], flush=True)"
)


def run_hung_realtime_deadline_child():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, os.path.join(repo_root, "src"))
    from spendguard.manage.token_operations import queue_planner
    from spendguard.storm_coalescer import StormCoalescer, _Pending

    callback_blocker = threading.Event()

    def execute_realtime_that_never_returns(_request):
        callback_blocker.wait()

    coalescer = StormCoalescer(
        batch_chunk_planner=queue_planner.plan_batch_chunks,
        execute_realtime=execute_realtime_that_never_returns,
        execute_batch=lambda _requests: {},
        sustainable_rate_per_s=1.0 / REALTIME_HORIZON_S,
        horizon_s=REALTIME_HORIZON_S,
        provider=TEST_PROVIDER,
    )
    pending = _Pending("hung realtime request", EXPECTED_TIMEOUT_COUNT)
    surfaced_stderr = io.StringIO()
    runner_scale = effective_runner_budget_scale()
    print(CHILD_READY_MARKER, flush=True)
    faulthandler.dump_traceback_later(
        REALTIME_HORIZON_S * TRACEBACK_WATCHDOG_MULTIPLIER * runner_scale, exit=True)
    started_at = time.monotonic()
    with contextlib.redirect_stderr(surfaced_stderr):
        rerouted = coalescer._run_realtime_paced([pending])
    elapsed_s = time.monotonic() - started_at
    faulthandler.cancel_dump_traceback_later()

    surfaced = surfaced_stderr.getvalue()
    assert elapsed_s < REALTIME_HORIZON_S * COORDINATOR_RETURN_MULTIPLIER * runner_scale, elapsed_s
    assert rerouted == [pending]
    assert coalescer.realtime_timeout_rerouted == EXPECTED_TIMEOUT_COUNT
    assert TEST_PROVIDER in surfaced
    assert str(EXPECTED_TIMEOUT_COUNT) in surfaced
    print("PASS elapsed=%.3fs rerouted=%d surfaced=%r" %
          (elapsed_s, coalescer.realtime_timeout_rerouted, surfaced.strip()), flush=True)
    os._exit(0)  # the deliberately blocked callback is process-contained and must never be released by the test


def wait_for_ready_then_collect(command, child_environment, startup_watchdog, coordinator_watchdog):
    """Bound child startup separately from the coordinator interval under test."""
    child = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        env=child_environment,
    )
    try:
        ready, _, _ = select.select([child.stdout], [], [], startup_watchdog)
        assert ready, "child did not signal readiness before startup watchdog"
        marker = child.stdout.readline().decode().strip()
        assert marker == CHILD_READY_MARKER, "unexpected child startup output: %r" % marker
        stdout, stderr = child.communicate(timeout=coordinator_watchdog)
        stdout, stderr = stdout.decode(), stderr.decode()
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
    assert child.returncode == 0, "stdout=%s\nstderr=%s" % (stdout, stderr)
    assert "PASS" in stdout, stdout
    return stdout


def verify_startup_readiness_excludes_coordinator_watchdog():
    runner_scale = effective_runner_budget_scale()
    command = [sys.executable, "-c", STARTUP_PROBE_CODE, str(STARTUP_PROBE_DELAY_S * runner_scale),
               CHILD_READY_MARKER, "PASS"]
    startup_watchdog = STARTUP_WATCHDOG_SECONDS * runner_scale
    coordinator_watchdog = STARTUP_PROBE_COORDINATOR_TIMEOUT_S * runner_scale
    try:
        subprocess.run(command, capture_output=True, timeout=coordinator_watchdog, check=True)
    except subprocess.TimeoutExpired:
        pass  # The former combined watchdog counts startup and fails this probe.
    else:
        raise AssertionError("combined watchdog unexpectedly survived delayed readiness")
    output = wait_for_ready_then_collect(command, dict(os.environ), startup_watchdog, coordinator_watchdog)
    assert output.strip() == "PASS", output


def run_realtime_deadline_subprocess_watchdog():
    child_environment = dict(os.environ)
    child_environment[CHILD_MODE_ENV] = "1"
    repo_source = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
    existing_pythonpath = child_environment.get("PYTHONPATH")
    child_environment["PYTHONPATH"] = (repo_source + os.pathsep + existing_pythonpath
                                       if existing_pythonpath else repo_source)
    watchdog = REALTIME_HORIZON_S * SUBPROCESS_WATCHDOG_MULTIPLIER * effective_runner_budget_scale()
    startup_watchdog = STARTUP_WATCHDOG_SECONDS * effective_runner_budget_scale()
    stdout = wait_for_ready_then_collect([sys.executable, os.path.abspath(__file__)], child_environment,
                                        startup_watchdog, watchdog)
    print(stdout.strip())


if __name__ == "__main__":
    if os.environ.get(CHILD_MODE_ENV):
        run_hung_realtime_deadline_child()
    else:
        verify_startup_readiness_excludes_coordinator_watchdog()
        run_realtime_deadline_subprocess_watchdog()
