"""Self-bounded regression guard for bulk_delegate's fan and hedge coordinator deadlines."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-balance-fan-coordinator-deadline-")
import json
import os
import subprocess
import sys
import tempfile
from _runner_budget_calibration import effective_runner_budget_scale


CHILD_MODE_ENV = "SPENDGUARD_FAN_DEADLINE_CHILD"
INJECTED_DEADLINE_S = 0.04
HEDGE_WINDOW_MS = 1
FAN_TASK_COUNT = 3
FAN_WORKER_COUNT = FAN_TASK_COUNT
HEDGE_TASK_COUNT = 1
HEDGE_WORKER_COUNT = HEDGE_TASK_COUNT
SCENARIO_COUNT = 3
# The adapters deliberately hang; real-time watchdogs bound failures in the test
# harness, while coordinator deadlines themselves use the controlled clock.
COORDINATOR_RETURN_MULTIPLIER = 50.0
TRACEBACK_WATCHDOG_MULTIPLIER = 2.0
SUBPROCESS_WATCHDOG_MULTIPLIER = 2.0
EXPECTED_RETURN_CODE = 0
FAILURE_RETURN_CODE = 1
JSON_INDENT = 2


def _src_root():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")


def _load_worktree_spendguard():
    # A gated interpreter's startup hook may have imported its installed spendguard before this script starts.
    # Remove that cached package so the guard always exercises this worktree's source, while retaining the SDK
    # monkeypatches the gate already installed in the interpreter.
    for module_name in tuple(sys.modules):
        if module_name == "spendguard" or module_name.startswith("spendguard."):
            del sys.modules[module_name]
    sys.path.insert(0, _src_root())
    from spendguard import adapters, dispatch, lane_balance, lane_bandit, lane_catalog, lane_economics
    return adapters, dispatch, lane_balance, lane_bandit, lane_catalog, lane_economics


def _run_child():
    import concurrent.futures
    import faulthandler
    import threading
    import types
    adapters, dispatch, lane_balance, lane_bandit, lane_catalog, lane_economics = _load_worktree_spendguard()
    from spendguard.generate.execution import execution_accessors

    fan_bound_s = lane_balance._bulk_fan_coordinator_bound_s(
        INJECTED_DEADLINE_S, FAN_TASK_COUNT, FAN_WORKER_COUNT)
    hedge_bound_s = (
        lane_balance._bulk_task_coordinator_bound_s(INJECTED_DEADLINE_S)
        + HEDGE_WINDOW_MS / 1000.0
    )
    scenario_bound_s = max(fan_bound_s, hedge_bound_s) * COORDINATOR_RETURN_MULTIPLIER * effective_runner_budget_scale()
    child_watchdog_s = scenario_bound_s * SCENARIO_COUNT * TRACEBACK_WATCHDOG_MULTIPLIER
    faulthandler.dump_traceback_later(child_watchdog_s, exit=True)

    arms = [("primary-lane", "primary-model"), ("hedge-lane", "hedge-model")]
    lane_catalog.arms = lambda flt=None: list(arms)
    lane_catalog.lane_provider = lambda lane: "primary-provider" if lane == arms[0][0] else "hedge-provider"
    lane_bandit._arm_cooling = lambda lane, use_name: False
    lane_bandit.arm_stats = lambda intent: {arm: {"winrate": 1.0, "trials": 2} for arm in arms}
    adapters._lane_cooling = lambda lane: False
    lane_economics.prompt_lane_reserved = lambda lane: False
    dispatch.acquire_or_none = lambda *args, **kwargs: 0.0
    dispatch.release = lambda *args, **kwargs: None

    never_returns = threading.Event()
    fan_hung_started = threading.Event()
    hung_prompts = set()
    local_clock = threading.local()
    worker_started = {}
    hedge_wait_widths = []
    fast_fan_futures = []

    def deadline_clock_monotonic():
        return getattr(local_clock, "now", 0.0)

    def deadline_clock_executor(*args, **kwargs):
        executor = concurrent.futures.ThreadPoolExecutor(*args, **kwargs)
        submit = executor.submit

        def deadline_clock_submit(fn, *submit_args, **submit_kwargs):
            started = threading.Event()

            def deadline_clock_started_call():
                local_clock.adapter_started = started
                return fn(*submit_args, **submit_kwargs)

            future = submit(deadline_clock_started_call)
            worker_started[future] = started
            if "fan-ok-a" in submit_args or "fan-ok-b" in submit_args:
                fast_fan_futures.append(future)
            return future

        executor.submit = deadline_clock_submit
        return executor

    def deadline_clock_wait(futures, timeout, return_when):
        hedge_wait_widths.append(len(futures))
        for future in futures:
            while not future.done() and not worker_started[future].wait(INJECTED_DEADLINE_S):
                pass
        done, pending = concurrent.futures.wait(futures, timeout=0, return_when=return_when)
        if not done:
            local_clock.now = deadline_clock_monotonic() + timeout
        return done, pending

    def deadline_clock_as_completed(futures, timeout):
        assert timeout > 0
        completed_count = len(futures) - 1 if len(futures) > HEDGE_TASK_COUNT else len(futures)
        iterator = concurrent.futures.as_completed(futures)
        for _ in range(completed_count):
            yield next(iterator)
        if completed_count < len(futures):
            fan_hung_started.wait()
            local_clock.now = deadline_clock_monotonic() + timeout
            raise concurrent.futures.TimeoutError()

    lane_balance._fan_runtime_dependencies = lambda: (
        types.SimpleNamespace(monotonic=deadline_clock_monotonic),
        types.SimpleNamespace(ThreadPoolExecutor=deadline_clock_executor,
                              FIRST_COMPLETED=concurrent.futures.FIRST_COMPLETED,
                              TimeoutError=concurrent.futures.TimeoutError,
                              wait=deadline_clock_wait, as_completed=deadline_clock_as_completed))

    original_fan_clock = lane_balance.FanAdmissionClock
    fan_clock_count = [0]

    class DeadlineFixtureEvent:
        def set(self):
            pass

        def clear(self):
            pass

        def wait(self, timeout):
            fan_hung_started.wait()
            for future in fast_fan_futures:
                future.result()
            local_clock.now = deadline_clock_monotonic() + timeout

    def deadline_fixture_fan_clock(*args, **kwargs):
        clock = original_fan_clock(*args, **kwargs)
        fan_clock_count[0] += 1
        if fan_clock_count[0] == 1:
            clock.event = DeadlineFixtureEvent()
        return clock

    lane_balance.FanAdmissionClock = deadline_fixture_fan_clock

    def injected_provider_call(model, prompt, **kwargs):
        is_hung = prompt in hung_prompts
        local_clock.adapter_started.set()
        if prompt == "fan-hung":
            fan_hung_started.set()
        if is_hung:
            never_returns.wait()
        return {"text": "served:" + str(prompt), "cost": 0.0, "model": model.split(":", 1)[-1],
                "provider": model.split(":", 1)[0], "executor": "lane"}

    def injected_adapter_call(model, prompt, **kwargs):
        return execution_accessors.admit_prepared_provider_call(injected_provider_call, model, prompt, **kwargs)

    adapters.call = injected_adapter_call
    report = {}

    dispatch.lane_free = lambda lane: 10 if lane == arms[0][0] else 5
    hung_prompts.clear()
    hung_prompts.add("fan-hung")
    settled_fan_rows = {}
    fan_rows = lane_balance.bulk_delegate(
        ["fan-hung", "fan-ok-a", "fan-ok-b"], "fan-deadline-guard", max_workers=FAN_WORKER_COUNT,
        chunk_size=FAN_TASK_COUNT, deadline_s=INJECTED_DEADLINE_S,
        settled_result_callback=lambda index, row: settled_fan_rows.update({index: row}))
    report["fan_clock_s"] = deadline_clock_monotonic()
    assert fan_rows[0]["reason"] == "past_grace"
    assert fan_rows[0]["outcome"] == execution_accessors.DEADLINE_EXCEEDED
    assert settled_fan_rows[0] == fan_rows[0]
    assert fan_rows[0]["text"] is None and fan_rows[0]["billed"] is False
    assert [row["text"] for row in fan_rows[1:]] == ["served:fan-ok-a", "served:fan-ok-b"]

    local_clock.now = 0.0
    dispatch.lane_free = lambda lane: 10 if lane == arms[0][0] else 0
    hung_prompts.clear()
    hung_prompts.add("hedge-no-spare")
    no_spare_rows = lane_balance.bulk_delegate(
        ["hedge-no-spare"], "hedge-no-spare-guard", max_workers=HEDGE_WORKER_COUNT,
        deadline_s=INJECTED_DEADLINE_S, hedge_ms=HEDGE_WINDOW_MS)
    assert no_spare_rows[0]["reason"] == "hedge_coordinator_timeout"

    local_clock.now = 0.0
    dispatch.lane_free = lambda lane: 10 if lane == arms[0][0] else 5
    hung_prompts.clear()
    hung_prompts.add("hedge-both-hung")
    hedge_wait_widths.clear()
    both_hung_rows = lane_balance.bulk_delegate(
        ["hedge-both-hung"], "hedge-both-hung-guard", max_workers=HEDGE_WORKER_COUNT,
        deadline_s=INJECTED_DEADLINE_S, hedge_ms=HEDGE_WINDOW_MS)
    assert both_hung_rows[0]["reason"] == "hedge_coordinator_timeout"
    assert hedge_wait_widths[0] == HEDGE_WORKER_COUNT and len(arms) in hedge_wait_widths, hedge_wait_widths

    faulthandler.cancel_dump_traceback_later()
    print(json.dumps(report, sort_keys=True, indent=JSON_INDENT), flush=True)
    # Timed-out ThreadPoolExecutor workers are intentionally not joined and cannot be preempted. Exit after flushing
    # assertions so Python's interpreter shutdown cannot turn those deliberately wedged test threads into a hang.
    os._exit(EXPECTED_RETURN_CODE)


def _run_parent():
    _, _, lane_balance, _, _, _ = _load_worktree_spendguard()

    per_scenario_bound_s = lane_balance._bulk_fan_coordinator_bound_s(
        INJECTED_DEADLINE_S, FAN_TASK_COUNT, FAN_WORKER_COUNT) * COORDINATOR_RETURN_MULTIPLIER
    subprocess_watchdog_s = (
        per_scenario_bound_s * SCENARIO_COUNT * TRACEBACK_WATCHDOG_MULTIPLIER
        * SUBPROCESS_WATCHDOG_MULTIPLIER
    )
    child_environment = dict(os.environ)
    child_environment[CHILD_MODE_ENV] = "1"
    child_environment["PYTHONPATH"] = _src_root()
    child_environment["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-fan-coordinator-deadline-")
    child_environment["SPENDGUARD_TEST_ISOLATED"] = "1"
    child_environment["SPENDGUARD_NO_AUTOINSTALL"] = "1"
    completed = subprocess.run(
        [sys.executable, os.path.abspath(__file__)], env=child_environment, capture_output=True, text=True,
        timeout=subprocess_watchdog_s)
    if completed.returncode != EXPECTED_RETURN_CODE:
        print(completed.stdout)
        print(completed.stderr, file=sys.stderr)
        return FAILURE_RETURN_CODE
    print(completed.stdout.strip())
    print("OK test_lane_balance_fan_coordinator_deadline")
    return EXPECTED_RETURN_CODE


if __name__ == "__main__":
    if os.environ.get(CHILD_MODE_ENV):
        try:
            _run_child()
        except Exception:
            import traceback
            traceback.print_exc()
            os._exit(FAILURE_RETURN_CODE)
    sys.exit(_run_parent())
