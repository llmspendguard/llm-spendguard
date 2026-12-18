"""Guard for submit_storm's SYNC→ASYNC deadlock fix (Prompt-9 panel HIGH finding): a batch that hangs / exceeds the
collect window must surface as TYPED BACKPRESSURE at the collect deadline, NEVER an indefinite block of the caller
thread. Realtime rides the real governed path (xp_rate-paced); the batch executor here deliberately hangs so the
overflow cannot complete in time. Offline ($0): realtime via the FakeProvider wall; the hung batch is a gated Event.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-storm-submit-")
import math
import os
import sys
import tempfile
import threading
from _runner_budget_calibration import effective_runner_budget_scale

_RUNNER_SCALE = effective_runner_budget_scale()

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-storm-submit-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
os.environ["SPENDGUARD_DISPATCH_MANAGE_ALL"] = "1"
os.environ["SPENDGUARD_DISPATCH_RPM_ANTHROPIC"] = "300"     # rate 5/s → with horizon 1.0 * runner-budget-scale seconds a realtime share is served
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(_HERE), "src"))
sys.path.insert(0, _HERE)

import spendguard  # noqa: E402
spendguard.require = lambda: None
import storm_harness as H  # noqa: E402
from spendguard.manage.token_operations import storm_submit  # noqa: E402

MODEL = "anthropic:claude-haiku-4-5"
# The routing horizon grows with the runner's budget scale, and so does the number of requests the 5/s realtime
# path can absorb inside it. A fixed 20 all fit at the scale cap of 4.0, so nothing overflowed and the held batch
# never started. Growing the storm by the same factor keeps the overflow share the same at every scale.
STORM_REQUESTS_AT_UNIT_SCALE = 20
N = math.ceil(STORM_REQUESTS_AT_UNIT_SCALE * _RUNNER_SCALE)
COLLECT_TIMEOUT_S = 0.0
STORM_SUBMIT_PROMPTNESS_MULTIPLE = 10
STORM_SUBMIT_WATCHDOG_BASE_SECONDS = 1.5
STORM_SUBMIT_PROMPTNESS_SECONDS = STORM_SUBMIT_WATCHDOG_BASE_SECONDS * _RUNNER_SCALE * STORM_SUBMIT_PROMPTNESS_MULTIPLE
STORM_SUBMIT_RELEASE_MULTIPLE = 3
BATCH_RELEASE_TIMEOUT_S = STORM_SUBMIT_PROMPTNESS_SECONDS * STORM_SUBMIT_RELEASE_MULTIPLE
fails = []


class SubmitReadyCoalescer(storm_submit.StormCoalescer):
    """Begin the collection window only after the realtime path has resolved once."""

    def __init__(self, **kwargs):
        # Preserve the routing horizon, but let the test watchdog govern readiness.
        # Otherwise a slow callback is rerouted to the deliberately held batch.
        kwargs["realtime_timeout_for"] = lambda request: BATCH_RELEASE_TIMEOUT_S
        super().__init__(**kwargs)
        self.storm_fan_enqueued = threading.Event()

    def submit_all(self, requests):
        futures = super().submit_all(requests)
        self.storm_fan_enqueued.set()
        first_result_ready = threading.Event()
        futures[0].add_done_callback(lambda future: first_result_ready.set())
        if not first_result_ready.wait(STORM_SUBMIT_PROMPTNESS_SECONDS):
            raise TimeoutError("first result did not finish before test watchdog")
        if not batch_entered.wait(STORM_SUBMIT_PROMPTNESS_SECONDS):
            raise TimeoutError("batch did not enter before test watchdog")
        return futures

    def _drain_cohort(self):
        if not self.storm_fan_enqueued.wait(STORM_SUBMIT_PROMPTNESS_SECONDS):
            raise TimeoutError("fan did not finish enqueueing before test watchdog")
        return super()._drain_cohort()


def verify_condition(name, cond, extra=""):
    print(("  [OK]   " if cond else "  [RED]  ") + name + (("  — " + extra) if extra and not cond else ""))
    if not cond:
        fails.append(name)


fp = H.FakeProvider(cap=1000, window_s=1.0).install()
gate = threading.Event()
batch_entered = threading.Event()


def hold_storm_batch_until_released(items):
    batch_entered.set()
    gate.wait()
    return {cid: {"text": "late %s" % H._extract_canary(prompt), "status_code": 200}
            for cid, prompt in items}


storm_results = []
storm_errors = []
storm_caller_finished = threading.Event()


def invoke_held_batch_storm():
    try:
        storm_results.extend(storm_submit.submit_storm(
            [{"i": i} for i in range(N)], intent="acceptance:backpressure", model=MODEL,
            execute_batch=hold_storm_batch_until_released, deadline_s=1.0 * _RUNNER_SCALE,
            collect_timeout_s=COLLECT_TIMEOUT_S, system="terse", reasoning="minimal",
            prompt_for=lambda t: "do %s" % H.canary(t["i"]), max_workers=8))
    except BaseException as error:
        storm_errors.append(error)
    finally:
        storm_caller_finished.set()


original_coalescer = storm_submit.StormCoalescer
storm_submit.StormCoalescer = SubmitReadyCoalescer
storm_caller = threading.Thread(target=invoke_held_batch_storm)
try:
    storm_caller.start()
    completed = storm_caller_finished.wait(STORM_SUBMIT_PROMPTNESS_SECONDS)
    verify_condition("caller returns while batch remains held", completed)
    if storm_errors:
        raise storm_errors[0]
    res = storm_results
    served = sum(1 for r in res if r.get("text") and not r.get("error"))
    backpressure = sum(1 for r in res if r.get("served_via") == "backpressure")
    # The contract, not a hand-picked count: EVERY item is either served (realtime) or typed-backpressured — no hang,
    # no silent drop — and BOTH paths are exercised (the realtime share ran; the hung overflow became backpressure).
    verify_condition("every item is served OR typed-backpressure — no dropped request, no hang", served + backpressure == N,
                     extra="served=%d backpressure=%d sum!=%d" % (served, backpressure, N))
    verify_condition("the realtime share WAS served (combo ran, not all-backpressure)", served >= 1, extra="served=%d" % served)
    verify_condition("the hung overflow became TYPED BACKPRESSURE (not a silent success, not a hang)", backpressure >= 1,
                     extra="backpressure=%d" % backpressure)
    verify_condition("batch release remains held when the caller returns", not gate.is_set())
finally:
    gate.set()                                             # release the hung worker so the process exits cleanly
    storm_caller.join()
    storm_submit.StormCoalescer = original_coalescer
    fp.uninstall()

print("\n%s: test_storm_submit — %d checks RED" % ("ALL GREEN" if not fails else "RED", len(fails)))
sys.exit(1 if fails else 0)
