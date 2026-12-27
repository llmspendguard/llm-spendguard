"""Bulk fan admission waits and execution deadlines use separate clocks."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-fan-admission-clock-")
from unittest.mock import Mock, patch
import concurrent.futures
import threading
import types
from _runner_budget_calibration import scaled_test_hang_guard_seconds

TASK_DEADLINE = 2.0
LATE_ADMISSION = 6.0
TASKS = ("first", "second", "delayed")


def _run_admission_clock_fan(*, never_admitted, refuse_admission=False):
    from spendguard import adapters, dispatch, lane_balance, lane_bandit, lane_catalog, lane_economics

    now = [0.0]
    lock = threading.Lock()
    admission_waiting = threading.Event()
    release_admission = threading.Event()
    first_replies = threading.Event()
    state = {"dispatched": 0, "completed": 0, "waiting_budget": None}

    class CompletionObservedExecutor(concurrent.futures.ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            future = super().submit(*args, **kwargs)

            def record_completed_future(_future):
                with lock:
                    state["completed"] += 1
                    if state["completed"] == len(TASKS) - 1:
                        first_replies.set()

            future.add_done_callback(record_completed_future)
            return future

    class InjectedAdmissionEvent:
        def __init__(self):
            self.signal = threading.Event()
            self.released = False

        def set(self):
            self.signal.set()

        def clear(self):
            self.signal.clear()

        def wait(self, timeout):
            if not self.released:
                assert admission_waiting.wait(scaled_test_hang_guard_seconds())
                assert first_replies.wait(scaled_test_hang_guard_seconds())
                now[0] = LATE_ADMISSION
                self.released = True
                release_admission.set()
            assert self.signal.wait(scaled_test_hang_guard_seconds())

    class SimulatedFanTimeout(Exception):
        pass

    def simulated_as_completed(futures, timeout):
        if never_admitted:
            yield from concurrent.futures.as_completed(futures, timeout=timeout)
            return
        assert admission_waiting.wait(scaled_test_hang_guard_seconds())
        assert first_replies.wait(scaled_test_hang_guard_seconds())
        for future in futures:
            if future.done():
                yield future
        now[0] += timeout
        raise SimulatedFanTimeout()

    dependencies = types.SimpleNamespace(ThreadPoolExecutor=CompletionObservedExecutor,
                                         TimeoutError=SimulatedFanTimeout,
                                         as_completed=simulated_as_completed)
    clock_type = getattr(lane_balance, "FanAdmissionClock", None)

    def injected_clock(*args, **kwargs):
        clock = clock_type(*args, **kwargs)
        clock.event = threading.Event() if never_admitted or refuse_admission else InjectedAdmissionEvent()
        return clock

    def fake_call(model, prompt, **kwargs):
        if refuse_admission:
            from spendguard.manage.admission.spend_refusal_error import SpendGateRefused
            refusal = SpendGateRefused("codex admission wait exceeded bound")
            refusal.reason = "dispatch_saturated"
            raise refusal
        assert lane_balance._execution_accessors.bulk_fan_admission_context.get()[1]()
        return {"text": "served:" + prompt, "cost": 0.0, "model": model, "executor": "test-lane"}

    def dispatch_admission(provider, model, timeout, **kwargs):
        if never_admitted:
            return None
        if refuse_admission:
            return 0.0
        with lock:
            state["dispatched"] += 1
            waiting = state["dispatched"] == len(TASKS)
        if waiting:
            state["waiting_budget"] = timeout
            admission_waiting.set()
            assert release_admission.wait(scaled_test_hang_guard_seconds())
            if now[0] >= timeout:
                return None
        return 0.0

    patches = [patch.object(lane_catalog, "arms", return_value=[("test-lane", "test-model")]),
               patch.object(lane_catalog, "lane_provider", return_value="test-provider"),
               patch.object(lane_bandit, "arm_stats", return_value={}),
               patch.object(lane_bandit, "_arm_cooling", return_value=False),
               patch.object(lane_economics, "prompt_lane_reserved", return_value=False),
               patch.object(adapters, "_lane_cooling", return_value=False),
               patch.object(adapters, "call", side_effect=fake_call),
               patch.object(dispatch, "lane_free", return_value=1),
               patch.object(dispatch, "_configured_lane_capacity", return_value=1),
               patch.object(dispatch, "acquire_or_none", side_effect=dispatch_admission),
               patch.object(dispatch, "release"),
               patch.object(lane_balance, "_fan_runtime_dependencies", return_value=(
                   types.SimpleNamespace(monotonic=lambda: now[0]), dependencies))]
    if clock_type is not None:
        patches.append(patch.object(lane_balance, "FanAdmissionClock", side_effect=injected_clock))
    from contextlib import ExitStack
    try:
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            rows = lane_balance.bulk_delegate(list(TASKS), "admission-clock-test", force=True,
                                               chunk_size=len(TASKS), deadline_s=TASK_DEADLINE, hedge_ms=0)
            return rows, state
    finally:
        release_admission.set()


def test_lane_fan_completes_after_old_ceiling_before_admission():
    rows, state = _run_admission_clock_fan(never_admitted=False)
    assert [row["text"] for row in rows] == ["served:" + task for task in TASKS], rows
    assert all(row["estimate_s"] == TASK_DEADLINE and row["elapsed_s"] >= 0
               and row["deadline_timing"] == "within_estimate" for row in rows), rows
    assert state["waiting_budget"] > LATE_ADMISSION


def test_lane_fan_unadmitted_call_names_dispatch_saturated():
    rows, _ = _run_admission_clock_fan(never_admitted=True)
    assert [row["reason"] for row in rows] == ["dispatch_saturated"] * len(TASKS), rows


def test_lane_fan_contains_codex_admission_refusal():
    rows, _ = _run_admission_clock_fan(never_admitted=False, refuse_admission=True)
    assert [row["reason"] for row in rows] == ["dispatch_saturated"] * len(TASKS), rows





def test_refused_admission_cannot_later_commit():
    from spendguard.manage.routing.lane_fan_coordination import FanAdmissionClock

    now = [0.0]
    clock = FanAdmissionClock([0], admission_bound=TASK_DEADLINE, execution_bound=TASK_DEADLINE,
                              monotonic=lambda: now[0])
    paused = threading.Event()
    resume = threading.Event()
    completed = threading.Event()
    provider_calls = []

    def paused_worker():
        try:
            assert clock.admission_remaining() > 0
            paused.set()
            assert resume.wait(scaled_test_hang_guard_seconds())
            if clock.record_fan_admission(0):
                provider_calls.append('called')
        finally:
            completed.set()

    worker = threading.Thread(target=paused_worker)
    worker.start()
    try:
        assert paused.wait(scaled_test_hang_guard_seconds())
        now[0] = TASK_DEADLINE
        assert clock.expired(0) == 'dispatch_saturated'
    finally:
        resume.set()
        assert completed.wait(scaled_test_hang_guard_seconds())
        worker.join(scaled_test_hang_guard_seconds())
    assert not worker.is_alive()
    assert provider_calls == []
    assert clock.expired(0) == 'dispatch_saturated'


def test_blocked_durable_admission_cannot_delay_expiry_or_dispatch():
    from spendguard.manage.routing.lane_fan_coordination import FanAdmissionClock

    now = [0.0]
    entered = threading.Event()
    resume = threading.Event()
    expiry_done = threading.Event()
    provider_calls = []
    expiry = []

    def durable_admission(index):
        entered.set()
        assert resume.wait(scaled_test_hang_guard_seconds())
        return True

    clock = FanAdmissionClock([0], admission_bound=TASK_DEADLINE, execution_bound=TASK_DEADLINE,
                              monotonic=lambda: now[0], admission_callback=durable_admission)

    def dispatch_after_admission():
        if clock.record_fan_admission(0):
            provider_calls.append('called')

    def check_expiry():
        expiry.append(clock.expired(0))
        expiry_done.set()

    worker = threading.Thread(target=dispatch_after_admission)
    worker.start()
    checker = None
    try:
        assert entered.wait(scaled_test_hang_guard_seconds())
        assert not clock.record_fan_admission(0)
        now[0] = TASK_DEADLINE
        checker = threading.Thread(target=check_expiry)
        checker.start()
        assert expiry_done.wait(scaled_test_hang_guard_seconds()), 'durable callback blocked clock expiry'
    finally:
        resume.set()
        worker.join(scaled_test_hang_guard_seconds())
        if checker is not None:
            checker.join(scaled_test_hang_guard_seconds())
    assert not worker.is_alive()
    assert checker is not None and not checker.is_alive()
    assert expiry == ['dispatch_saturated']
    assert provider_calls == []

    now[0] = 0.0
    def admission_crosses_deadline(index):
        now[0] = TASK_DEADLINE
        return True

    fresh_clock = FanAdmissionClock([0], admission_bound=TASK_DEADLINE, execution_bound=TASK_DEADLINE,
                                   monotonic=lambda: now[0], admission_callback=admission_crosses_deadline)
    assert not fresh_clock.record_fan_admission(0)
    assert fresh_clock.admitted_at(0) is None


def test_admitted_task_cannot_be_refused_at_admission_deadline():
    from spendguard.manage.routing.lane_fan_coordination import FanAdmissionClock

    now = [0.0]
    clock = FanAdmissionClock([0], admission_bound=TASK_DEADLINE, execution_bound=TASK_DEADLINE,
                              monotonic=lambda: now[0])
    now[0] = TASK_DEADLINE / 2
    assert clock.record_fan_admission(0) is True
    now[0] = TASK_DEADLINE
    assert clock.expired(0) is None


def test_task_deadlines_are_immutable_and_committed_once():
    from dataclasses import FrozenInstanceError
    from spendguard.manage.routing.lane_fan_coordination import FanAdmissionClock

    now = [TASK_DEADLINE]
    clock = FanAdmissionClock([0], admission_bound=TASK_DEADLINE, execution_bound=TASK_DEADLINE,
                              monotonic=lambda: now[0])
    queued = clock.task_deadlines(0)
    assert queued.admission_deadline == TASK_DEADLINE * 2
    assert queued.execution_deadline is None
    now[0] += TASK_DEADLINE / 2
    assert clock.record_fan_admission(0)
    committed = clock.task_deadlines(0)
    assert committed is queued
    assert committed.admission_deadline == queued.admission_deadline
    assert committed.task_admitted_at == now[0]
    assert committed.execution_deadline == now[0] + committed.graced_budget(TASK_DEADLINE)
    try:
        committed.execution_deadline = now[0]
    except FrozenInstanceError:
        pass
    else:
        raise AssertionError("task deadline snapshot must be immutable")
    now[0] += TASK_DEADLINE
    assert not clock.record_fan_admission(0)
    assert clock.task_deadlines(0) is committed
    assert clock.deadline(0) == committed.execution_deadline


def test_stalled_prompt_cannot_dispatch_after_admission_deadline():
    from contextlib import ExitStack
    from spendguard import adapters, dispatch, lane_balance, lane_bandit, lane_catalog, lane_economics

    now = [0.0]
    preparing = threading.Event()
    resume = threading.Event()
    released = threading.Event()
    clocks = []
    original_clock = lane_balance.FanAdmissionClock

    def injected_clock(*args, **kwargs):
        clock = original_clock(*args, **kwargs)
        clocks.append(clock)
        return clock

    def stalled_prompt(task):
        preparing.set()
        assert resume.wait(scaled_test_hang_guard_seconds())
        return task

    def expire_preparation():
        assert preparing.wait(scaled_test_hang_guard_seconds())
        now[0] = clocks[0].started + clocks[0].admission_bound
        clocks[0].event.set()

    patches = [patch.object(lane_catalog, "arms", return_value=[("test-lane", "test-model")]),
               patch.object(lane_catalog, "lane_provider", return_value="test-provider"),
               patch.object(lane_bandit, "arm_stats", return_value={}),
               patch.object(lane_bandit, "_arm_cooling", return_value=False),
               patch.object(lane_economics, "prompt_lane_reserved", return_value=False),
               patch.object(adapters, "_lane_cooling", return_value=False),
               patch.object(dispatch, "lane_free", return_value=1),
               patch.object(dispatch, "_configured_lane_capacity", return_value=1),
               patch.object(dispatch, "acquire_or_none", return_value=0),
               patch.object(dispatch, "release", side_effect=lambda *args, **kwargs: released.set()),
               patch.object(lane_balance, "FanAdmissionClock", side_effect=injected_clock),
               patch.object(lane_balance, "_fan_runtime_dependencies", return_value=(
                   types.SimpleNamespace(monotonic=lambda: now[0]), concurrent.futures))]
    controller = threading.Thread(target=expire_preparation)
    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        provider = Mock()
        stack.enter_context(patch.object(
            lane_balance._execution_accessors, "resolve_call",
            side_effect=lambda *args, **kwargs: lane_balance._execution_accessors.admit_prepared_provider_call(
                provider, *args, **kwargs)))
        controller.start()
        try:
            rows = lane_balance.bulk_delegate(["task"], "admission-prompt-race", force=True,
                                              prompt_for=stalled_prompt, deadline_s=TASK_DEADLINE, hedge_ms=0)
        finally:
            resume.set()
            controller.join(scaled_test_hang_guard_seconds())
            assert released.wait(scaled_test_hang_guard_seconds())
        assert not controller.is_alive()
        assert provider.call_count == 0
        assert rows[0]["reason"] == "dispatch_saturated", rows


def test_paused_local_worker_never_calls_after_coordinator_refusal():
    from contextlib import ExitStack
    from spendguard import adapters, dispatch, lane_balance, lane_bandit, lane_catalog, lane_economics

    def run_local_admission_scenario(pinned):
        now = [0.0]
        paused = threading.Event()
        resume = threading.Event()
        worker_done = threading.Event()
        clocks = []
        original_clock = lane_balance.FanAdmissionClock

        def injected_clock(*args, **kwargs):
            clock = original_clock(*args, **kwargs)
            original_commit = clock.record_fan_admission

            def paused_commit(index, execution_bound=None):
                paused.set()
                assert resume.wait(scaled_test_hang_guard_seconds())
                return original_commit(index, execution_bound)
            clock.record_fan_admission = paused_commit
            clocks.append(clock)
            return clock

        def expire_pending():
            assert paused.wait(scaled_test_hang_guard_seconds())
            now[0] = clocks[0].started + clocks[0].admission_bound
            clocks[0].event.set()

        patches = [patch.object(lane_catalog, "arms", return_value=[("test-lane", "test-model")]),
                   patch.object(lane_catalog, "lane_provider", return_value="test-provider"),
                   patch.object(lane_bandit, "arm_stats", return_value={}),
                   patch.object(lane_bandit, "_arm_cooling", return_value=False),
                   patch.object(lane_economics, "prompt_lane_reserved", return_value=False),
                   patch.object(adapters, "_lane_cooling", return_value=False),
                   patch.object(dispatch, "lane_free", return_value=1),
                   patch.object(dispatch, "_configured_lane_capacity", return_value=1),
                   patch.object(dispatch, "acquire_or_none", return_value=0),
                   patch.object(dispatch, "release", side_effect=lambda *args, **kwargs: worker_done.set()),
                   patch.object(lane_balance, "FanAdmissionClock", side_effect=injected_clock),
                   patch.object(lane_balance, "_fan_runtime_dependencies", return_value=(
                       types.SimpleNamespace(monotonic=lambda: now[0]), concurrent.futures))]
        controller = threading.Thread(target=expire_pending)
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            provider = Mock()
            stack.enter_context(patch.object(
                lane_balance._execution_accessors, "resolve_call",
                side_effect=lambda *args, **kwargs: lane_balance._execution_accessors.admit_prepared_provider_call(
                    provider, *args, **kwargs)))
            controller.start()
            try:
                options = {"model_for": lambda task: "test-provider:test-model"} if pinned else {}
                rows = lane_balance.bulk_delegate(["task"], "admission-race", force=True,
                                                  deadline_s=TASK_DEADLINE, hedge_ms=0, **options)
                assert rows[0]["reason"] == "dispatch_saturated", rows
            finally:
                resume.set()
                controller.join(scaled_test_hang_guard_seconds())
                assert worker_done.wait(scaled_test_hang_guard_seconds())
            assert not controller.is_alive()
            assert provider.call_count == 0

    for pinned in (False, True):
        run_local_admission_scenario(pinned)


def test_task_deadline_grace_records_estimate_and_elapsed():
    from spendguard.manage.routing.lane_fan_coordination import FanAdmissionClock

    now = [0.0]
    with patch.dict("os.environ", {"SPENDGUARD_TASK_DEADLINE_GRACE": "0.3"}):
        clock = FanAdmissionClock([0], admission_bound=TASK_DEADLINE, execution_bound=TASK_DEADLINE,
                                  monotonic=lambda: now[0])
        assert clock.record_fan_admission(0)
        deadline = clock.task_deadlines(0)
        assert deadline.execution_deadline == TASK_DEADLINE * 1.3
        assert deadline.timing_outcome(TASK_DEADLINE / 2) == {"estimate_s": TASK_DEADLINE, "elapsed_s": TASK_DEADLINE / 2, "deadline_timing": "within_estimate"}
        assert deadline.timing_outcome(TASK_DEADLINE * 1.1)["deadline_timing"] == "within_grace"
        assert deadline.timing_outcome(TASK_DEADLINE * 1.4)["deadline_timing"] == "past_grace"
    for invalid in ("0.1", "0.6", "nan"):
        with patch.dict("os.environ", {"SPENDGUARD_TASK_DEADLINE_GRACE": invalid}):
            try:
                FanAdmissionClock([0], admission_bound=TASK_DEADLINE, execution_bound=TASK_DEADLINE,
                                  monotonic=lambda: now[0])
            except ValueError:
                pass
            else:
                raise AssertionError("invalid grace accepted: " + invalid)


def test_remote_task_deadline_keeps_original_grace():
    from spendguard.manage.routing.lane_fan_coordination import TaskDeadlines

    for grace in (0.2, 0.5):
        with patch.dict("os.environ", {"SPENDGUARD_TASK_DEADLINE_GRACE": str(grace)}):
            clock = TaskDeadlines(TASK_DEADLINE)
        clock.publish_remote_admission(0.0, TASK_DEADLINE * (1 + grace), TASK_DEADLINE, grace)
        clock.publish_remote_admission(0.0, TASK_DEADLINE * (1 + grace), TASK_DEADLINE, grace)
        for invalid in (float("nan"), float("inf"), 0.1, 0.6, 0.3 if grace == 0.2 else 0.4):
            try:
                clock.publish_remote_admission(0.0, TASK_DEADLINE * (1 + grace), TASK_DEADLINE, invalid)
            except ValueError:
                pass
            else:
                raise AssertionError("remote deadline accepted changed or invalid grace")
            assert clock.grace == grace
            assert clock.execution_deadline == TASK_DEADLINE * (1 + grace)


if __name__ == "__main__":
    test_lane_fan_completes_after_old_ceiling_before_admission()
    test_lane_fan_unadmitted_call_names_dispatch_saturated()
    test_lane_fan_contains_codex_admission_refusal()
    test_stalled_prompt_cannot_dispatch_after_admission_deadline()
    test_paused_local_worker_never_calls_after_coordinator_refusal()
    test_refused_admission_cannot_later_commit()
    test_blocked_durable_admission_cannot_delay_expiry_or_dispatch()
    test_admitted_task_cannot_be_refused_at_admission_deadline()
    test_task_deadlines_are_immutable_and_committed_once()
    test_task_deadline_grace_records_estimate_and_elapsed()
    test_remote_task_deadline_keeps_original_grace()
    print("OK test_lane_fan_admission_clock")
