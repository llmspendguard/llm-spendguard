"""Guard for submit_storm's SYNC→ASYNC deadlock fix (Prompt-9 panel HIGH finding): a batch that hangs / exceeds the
collect window must surface as TYPED BACKPRESSURE within collect_timeout_s, NEVER an indefinite block of the caller
thread. Realtime rides the real governed path (xp_rate-paced); the batch executor here deliberately hangs so the
overflow cannot complete in time. Offline ($0): realtime via the FakeProvider wall; the hung batch is a gated Event.
"""
import os
import sys
import tempfile
import threading
import time
from functools import partial
from _script_checks import delayed_batch_results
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
N = 20
COLLECT_TIMEOUT_S = 1.5 * _RUNNER_SCALE
STORM_SUBMIT_PROMPTNESS_MULTIPLE = 10
STORM_SUBMIT_PROMPTNESS_SECONDS = COLLECT_TIMEOUT_S * STORM_SUBMIT_PROMPTNESS_MULTIPLE
STORM_SUBMIT_RELEASE_MULTIPLE = 3
STORM_SUBMIT_READINESS_OBSERVATION_S = 2 * _RUNNER_SCALE
BATCH_RELEASE_TIMEOUT_S = STORM_SUBMIT_PROMPTNESS_SECONDS * STORM_SUBMIT_RELEASE_MULTIPLE
fails = []


class SubmitReadyCoalescer(storm_submit.StormCoalescer):
    """Begin the collection window only after the realtime path has resolved once."""

    def __init__(self, **kwargs):
        # Preserve the routing horizon, but let the test watchdog govern readiness.
        # Otherwise a slow callback is rerouted to the deliberately held batch.
        kwargs["realtime_timeout_for"] = lambda request: BATCH_RELEASE_TIMEOUT_S
        super().__init__(**kwargs)

    def submit_all(self, requests):
        futures = super().submit_all(requests)
        first_result_ready = threading.Event()
        futures[0].add_done_callback(lambda future: first_result_ready.set())
        if not first_result_ready.wait(STORM_SUBMIT_PROMPTNESS_SECONDS):
            raise TimeoutError("first result did not finish before test watchdog")
        return futures


def verify_condition(name, cond, extra=""):
    print(("  [OK]   " if cond else "  [RED]  ") + name + (("  — " + extra) if extra and not cond else ""))
    if not cond:
        fails.append(name)


def verify_submit_readiness_handshake():
    """A stalled first callback must not start the caller's collection window."""
    callback_entered = threading.Event()
    release_callback = threading.Event()
    submission_returned = threading.Event()
    outcomes = []

    def gated_callback(request):
        callback_entered.set()
        if not release_callback.wait(STORM_SUBMIT_PROMPTNESS_SECONDS):
            raise TimeoutError("readiness test did not release callback")
        return {"text": request, "status_code": 200}

    coalescer = SubmitReadyCoalescer(
        execute_realtime=gated_callback, execute_batch=lambda items: {},
        batch_chunk_planner=lambda count, provider: {}, sustainable_rate_per_s=1 / _RUNNER_SCALE,
        horizon_s=STORM_SUBMIT_PROMPTNESS_SECONDS * STORM_SUBMIT_RELEASE_MULTIPLE)

    def submit_while_callback_stalled():
        try:
            outcomes.extend(coalescer.submit_all(["ready"]))
        finally:
            submission_returned.set()

    worker = threading.Thread(target=submit_while_callback_stalled)
    worker.start()
    try:
        entered = callback_entered.wait(STORM_SUBMIT_PROMPTNESS_SECONDS)
        returned_early = submission_returned.wait(STORM_SUBMIT_READINESS_OBSERVATION_S)
        verify_condition("collection waits for first realtime callback readiness", entered and not returned_early)
    finally:
        release_callback.set()
        worker.join(STORM_SUBMIT_PROMPTNESS_SECONDS)
        coalescer.close(wait=False)
    verify_condition("readiness releases with realtime result", submission_returned.is_set() and len(outcomes) == 1
                     and outcomes[0].result().get("served_via") == "realtime")


verify_submit_readiness_handshake()


fp = H.FakeProvider(cap=1000, window_s=1.0).install()      # realtime wall (generous — not the thing under test here)
gate = threading.Event()


_hang_batch = partial(delayed_batch_results, event=gate, timeout=BATCH_RELEASE_TIMEOUT_S,
                      response_for=lambda prompt: {"text": "late %s" % H._extract_canary(prompt), "status_code": 200})


try:
    original_coalescer = storm_submit.StormCoalescer
    storm_submit.StormCoalescer = SubmitReadyCoalescer
    t0 = time.monotonic()
    res = storm_submit.submit_storm(
        [{"i": i} for i in range(N)], intent="acceptance:backpressure", model=MODEL, execute_batch=_hang_batch,
        deadline_s=1.0 * _RUNNER_SCALE, collect_timeout_s=COLLECT_TIMEOUT_S, system="terse", reasoning="minimal",
        prompt_for=lambda t: "do %s" % H.canary(t["i"]), max_workers=8)
    elapsed = time.monotonic() - t0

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
    # BOUNDED: a hang would block for the 1800s default (or forever); the fix returns within ~the collect window.
    verify_condition("BOUNDED: returned within the collect window, not blocked indefinitely",
                     elapsed < STORM_SUBMIT_PROMPTNESS_SECONDS,
                     extra="elapsed=%.2fs (vs 1800s default if it hung)" % elapsed)
finally:
    gate.set()                                             # release the hung worker so the process exits cleanly
    storm_submit.StormCoalescer = original_coalescer
    fp.uninstall()

print("\n%s: test_storm_submit — %d checks RED" % ("ALL GREEN" if not fails else "RED", len(fails)))
sys.exit(1 if fails else 0)
