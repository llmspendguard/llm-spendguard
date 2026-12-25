"""A hung injected realtime callback cannot wedge StormCoalescer's coordinator.

The child process is intentional: the callback blocks forever, so process containment is the only honest cleanup.
What is asserted is the wait the coordinator asks for, never how fast the machine ran it: a slow run passes and an
unbounded or over-long wait fails. The in-child faulthandler and the parent subprocess timeout only stop a broken run
from hanging CI, so both are far longer than a correct run needs.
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
CLOCK_ROUNDING_ALLOWANCE_S = 1e-6  # deadline minus now is float arithmetic on a large clock reading
STARTUP_WATCHDOG_SECONDS = 30
HUNG_COORDINATOR_TRACEBACK_SECONDS = 30
HUNG_CHILD_WATCHDOG_SECONDS = 60
CHILD_MODE_ENV = "SPENDGUARD_STORM_REALTIME_DEADLINE_CHILD"
TEST_PROVIDER = "deadline-test-provider"
EXPECTED_TIMEOUT_COUNT = 1
CHILD_READY_MARKER = "READY"
# Seconds on the probe's own clock, which moves only when the probe moves it.
STARTUP_PROBE_COORDINATOR_BUDGET_S = 1.0
STARTUP_PROBE_DELAY_S = 10.0
STARTUP_PROBE_RELEASE = b"\n"
STARTUP_PROBE_CODE = (
    "import sys; sys.stdin.readline(); print(sys.argv[1], flush=True); "
    "sys.stdin.readline(); print(sys.argv[2], flush=True)"
)


def run_hung_realtime_deadline_child():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, os.path.join(repo_root, "src"))
    from spendguard.manage.token_operations import queue_planner
    from spendguard.storm_coalescer import StormCoalescer, _Pending

    callback_blocker = threading.Event()
    callback_entered = threading.Event()
    coordinator_waits_s = []

    def execute_realtime_that_never_returns(_request):
        callback_entered.set()
        callback_blocker.wait()

    coalescer = StormCoalescer(
        batch_chunk_planner=queue_planner.plan_batch_chunks,
        execute_realtime=execute_realtime_that_never_returns,
        execute_batch=lambda _requests: {},
        sustainable_rate_per_s=1.0 / REALTIME_HORIZON_S,
        horizon_s=REALTIME_HORIZON_S,
        provider=TEST_PROVIDER,
    )
    submit_to_realtime_pool = coalescer._rt_pool.submit

    def submit_recording_coordinator_waits(*submission):
        attempt = submit_to_realtime_pool(*submission)
        wait_for_attempt = attempt.result

        def record_wait_once_callback_hangs(timeout=None):
            coordinator_waits_s.append(timeout)
            callback_entered.wait()
            return wait_for_attempt(timeout=timeout)

        attempt.result = record_wait_once_callback_hangs
        return attempt

    coalescer._rt_pool.submit = submit_recording_coordinator_waits
    pending = _Pending("hung realtime request", EXPECTED_TIMEOUT_COUNT)
    surfaced_stderr = io.StringIO()
    print(CHILD_READY_MARKER, flush=True)
    faulthandler.dump_traceback_later(
        HUNG_COORDINATOR_TRACEBACK_SECONDS * effective_runner_budget_scale(), exit=True)
    with contextlib.redirect_stderr(surfaced_stderr):
        rerouted = coalescer._run_realtime_paced([pending])
    faulthandler.cancel_dump_traceback_later()

    surfaced = surfaced_stderr.getvalue()
    assert callback_entered.is_set() and not callback_blocker.is_set()
    assert coordinator_waits_s, "the coordinator never waited on the realtime attempt"
    longest_allowed_wait_s = REALTIME_HORIZON_S + CLOCK_ROUNDING_ALLOWANCE_S
    assert all(wait_s is not None and wait_s <= longest_allowed_wait_s
               for wait_s in coordinator_waits_s), coordinator_waits_s
    assert rerouted == [pending]
    assert coalescer.realtime_timeout_rerouted == EXPECTED_TIMEOUT_COUNT
    assert TEST_PROVIDER in surfaced
    assert str(EXPECTED_TIMEOUT_COUNT) in surfaced
    print("PASS waits=%d rerouted=%d surfaced=%r" %
          (len(coordinator_waits_s), coalescer.realtime_timeout_rerouted, surfaced.strip()), flush=True)
    os._exit(0)  # the deliberately blocked callback is process-contained and must never be released by the test


class ChildStartupAndCoordinatorWaits:
    """The real clock and the two real waits that ``wait_for_ready_then_collect`` puts in order."""

    def read_watchdog_clock(self):
        return time.monotonic()

    def await_child_startup(self, child, startup_watchdog):
        ready, _, _ = select.select([child.stdout], [], [], startup_watchdog)
        return bool(ready)

    def collect_child_output(self, child, coordinator_time_left):
        return child.communicate(timeout=coordinator_time_left)


class HeldStartupProbeWaits(ChildStartupAndCoordinatorWaits):
    """Hold the child at both steps and move a private clock, so machine speed cannot change the outcome."""

    def __init__(self):
        self.probe_clock_s = 0.0
        self.coordinator_time_left_s = None

    def read_watchdog_clock(self):
        return self.probe_clock_s

    def await_child_startup(self, child, startup_watchdog):
        self.probe_clock_s += STARTUP_PROBE_DELAY_S
        child.stdin.write(STARTUP_PROBE_RELEASE)
        return super().await_child_startup(child, startup_watchdog)

    def collect_child_output(self, child, coordinator_time_left):
        self.coordinator_time_left_s = coordinator_time_left
        if coordinator_time_left <= 0:
            raise subprocess.TimeoutExpired(child.args, coordinator_time_left)
        return child.communicate(
            input=STARTUP_PROBE_RELEASE, timeout=HUNG_CHILD_WATCHDOG_SECONDS * effective_runner_budget_scale())


def wait_for_ready_then_collect(command, child_environment, startup_watchdog, coordinator_watchdog, child_waits):
    """Bound child startup separately from the coordinator interval, which begins only once the child is ready."""
    child = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        env=child_environment,
    )
    try:
        assert child_waits.await_child_startup(child, startup_watchdog), (
            "child did not signal readiness before startup watchdog")
        marker = child.stdout.readline().decode().strip()
        assert marker == CHILD_READY_MARKER, "unexpected child startup output: %r" % marker
        coordinator_deadline = child_waits.read_watchdog_clock() + coordinator_watchdog
        stdout, stderr = child_waits.collect_child_output(
            child, coordinator_deadline - child_waits.read_watchdog_clock())
        stdout, stderr = stdout.decode(), stderr.decode()
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
    assert child.returncode == 0, "stdout=%s\nstderr=%s" % (stdout, stderr)
    assert "PASS" in stdout, stdout
    return stdout


def verify_startup_readiness_excludes_coordinator_watchdog():
    """Startup outlasts the whole coordinator budget, yet the coordinator still gets all of that budget."""
    command = [sys.executable, "-c", STARTUP_PROBE_CODE, CHILD_READY_MARKER, "PASS"]
    held_waits = HeldStartupProbeWaits()
    output = wait_for_ready_then_collect(
        command, dict(os.environ), STARTUP_WATCHDOG_SECONDS * effective_runner_budget_scale(),
        STARTUP_PROBE_COORDINATOR_BUDGET_S, held_waits)
    assert output.strip() == "PASS", output
    assert held_waits.probe_clock_s > STARTUP_PROBE_COORDINATOR_BUDGET_S, held_waits.probe_clock_s
    assert held_waits.coordinator_time_left_s == STARTUP_PROBE_COORDINATOR_BUDGET_S, (
        held_waits.coordinator_time_left_s)


def run_realtime_deadline_subprocess_watchdog():
    child_environment = dict(os.environ)
    child_environment[CHILD_MODE_ENV] = "1"
    repo_source = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
    existing_pythonpath = child_environment.get("PYTHONPATH")
    child_environment["PYTHONPATH"] = (repo_source + os.pathsep + existing_pythonpath
                                       if existing_pythonpath else repo_source)
    watchdog = HUNG_CHILD_WATCHDOG_SECONDS * effective_runner_budget_scale()
    startup_watchdog = STARTUP_WATCHDOG_SECONDS * effective_runner_budget_scale()
    stdout = wait_for_ready_then_collect([sys.executable, os.path.abspath(__file__)], child_environment,
                                        startup_watchdog, watchdog, ChildStartupAndCoordinatorWaits())
    print(stdout.strip())


if __name__ == "__main__":
    if os.environ.get(CHILD_MODE_ENV):
        run_hung_realtime_deadline_child()
    else:
        verify_startup_readiness_excludes_coordinator_watchdog()
        run_realtime_deadline_subprocess_watchdog()
