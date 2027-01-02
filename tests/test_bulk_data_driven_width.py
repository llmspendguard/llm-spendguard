"""Offline proof that plan fan width is learned and caller ceilings still win."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-bulk-width-")

import concurrent.futures
import inspect
import json
import os
import threading
import tempfile
import time
from contextlib import ExitStack
from unittest.mock import patch

from spendguard.manage.token_operations import dispatch
from spendguard.manage.routing import lane_balance
from _runner_budget_calibration import scaled_test_hang_guard_seconds


TASK_COUNT = 300
BULK_WIDTH_PRICING_PROVIDER = "openai"
BULK_FIRST_TASK_INDEX = 0
SMALL_PLAN_CAPACITY = 5
LARGE_PLAN_CAPACITY = 40
OLD_FAN_WIDTH = 24
KNOWN_PLAN_PROBE_SLOTS = 2
TARGET_ABOVE_OLD_WIDTH = OLD_FAN_WIDTH + 1
TEST_WAIT_SECONDS = 3
TEST_DEADLINE_SECONDS = 10
LARGE_JOB_TASK_COUNT = 10_000
SIMULATED_RESOURCE_THREAD_BOUND = 48
TARGET_ABOVE_OLD_CHUNK = 101
SIMULATED_SERVICE_SECONDS = 0.02
PAID_CALL_COST = 1
CAP_IN_CALLS = 20
RESUME_JOB_TASKS = 5_000
STOP_AFTER_SETTLEMENT = RESUME_JOB_TASKS // 2


class StandInPlan:
    def __init__(self, capacity, paid=False, service_delay=0):
        self.capacity = capacity
        self.paid = paid
        self.service_delay = service_delay
        self.condition = threading.Condition()
        self.active = 0
        self.waiting = 0
        self.peak = 0
        self.peak_waiting = 0
        self.paid_active = 0
        self.paid_peak = 0
        self.paid_sent = []
        self.sent = []
        self.release_wave = threading.Event()

    def acquire(self, *args, **kwargs):
        with self.condition:
            self.waiting += 1
            self.peak_waiting = max(self.peak_waiting, self.waiting)
            try:
                while self.capacity is not None and self.active >= self.capacity:
                    self.condition.wait()
                self.active += 1
                self.peak = max(self.peak, self.active)
                self.condition.notify_all()
            finally:
                self.waiting -= 1
        return 0.0

    def release(self, *args, **kwargs):
        with self.condition:
            self.active -= 1
            self.condition.notify_all()

    def call(self, model, task, **kwargs):
        from spendguard.generate.execution import execution_accessors

        admission = execution_accessors.bulk_fan_admission_context.get()
        if admission is not None and not self.paid:
            assert (fan_admission_allowed := admission[1]()), (('admission[1]()', fan_admission_allowed),)
        with self.condition:
            self.sent.append(task)
            self.condition.notify_all()
        if self.paid:
            return execution_accessors.admit_prepared_provider_call(
                self.paid_call, model, task, paid_provider_request=True)
        self.release_wave.wait()
        if self.service_delay:
            time.sleep(self.service_delay)  # Simulated short call duration; release_wave synchronizes the test.
        return {"text": task, "cost": 0, "model": model.split(":", 1)[1]}

    def paid_call(self, model, task):
        with self.condition:
            self.paid_sent.append(task)
            self.paid_active += 1
            self.paid_peak = max(self.paid_peak, self.paid_active)
            self.condition.notify_all()
        try:
            self.release_wave.wait()
            return {"text": task, "cost": PAID_CALL_COST, "model": model.split(":", 1)[1]}
        finally:
            with self.condition:
                self.paid_active -= 1
                self.condition.notify_all()

    def wait_for_active(self, target, future):
        def notify_active_plan_waiters(_completed):
            with self.condition:
                self.condition.notify_all()

        future.add_done_callback(notify_active_plan_waiters)
        with self.condition:
            self.condition.wait_for(lambda: self.active >= target or future.done())
            return self.active >= target


def run_stand_in_plan(capacity, *, requested_workers=None, saved_workers=None, chunk_size=None,
                      target=None, task_count=TASK_COUNT, resource_bound=None, observe_before_release=None,
                      paid=False, permit_paid_fallback=False, service_delay=0, budget_usd=None,
                      checkpoint=None, force=True, settled_result_callback=None, capture_error=False,
                      skip_bulk_gate=False):
    from spendguard.generate.execution import execution_accessors
    from spendguard.store.reference_data import reference_data_accessors

    plan = StandInPlan(capacity, paid=paid, service_delay=service_delay)
    if service_delay:
        plan.release_wave.set()
    original_limit = dispatch._limit

    def configured_limit(key, default=None, **kwargs):
        return (saved_workers if saved_workers is not None else default) if key == "global_concurrency" else original_limit(key, default, **kwargs)

    def observed_lane_window(key, chosen):
        return capacity

    tasks = [f"item-{index}" for index in range(task_count)]
    options = {"force": force, "refuse_billed": not (paid or permit_paid_fallback),
               "deadline_s": TEST_DEADLINE_SECONDS}
    if budget_usd is not None:
        options["budget_usd"] = budget_usd
    if checkpoint is not None:
        options["checkpoint"] = checkpoint
    if settled_result_callback is not None:
        options["settled_result_callback"] = settled_result_callback
    if requested_workers is not None:
        options["max_workers"] = requested_workers
    if chunk_size is not None:
        options["chunk_size"] = chunk_size
    start = time.monotonic()
    with ExitStack() as stack:
        stack.enter_context(patch.object(lane_balance, "_bulk_arms", return_value=[("plan", "model")]))
        stack.enter_context(patch.object(dispatch, "_limit", side_effect=configured_limit))
        stack.enter_context(patch.object(dispatch, "_configured_lane_capacity", return_value=None))
        stack.enter_context(patch.object(dispatch, "_lane_window_current", side_effect=observed_lane_window))
        stack.enter_context(patch.object(dispatch, "lane_free", side_effect=lambda lane: capacity or TASK_COUNT))
        stack.enter_context(patch.object(dispatch, "acquire_or_none", side_effect=plan.acquire))
        stack.enter_context(patch.object(dispatch, "release", side_effect=plan.release))
        stack.enter_context(patch.object(reference_data_accessors, "resolve_lane_provider", return_value=BULK_WIDTH_PRICING_PROVIDER))
        stack.enter_context(patch.object(execution_accessors, "resolve__lane_cooling", return_value=False))
        stack.enter_context(patch.object(execution_accessors, "resolve_call", side_effect=plan.call))
        if skip_bulk_gate:
            stack.enter_context(patch.object(lane_balance, "require_lane_bulk_gate"))
        if resource_bound is not None:
            stack.enter_context(patch.object(lane_balance, "measured_bulk_thread_bound",
                                             return_value=resource_bound, create=True))
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as coordinator:
            future = coordinator.submit(lane_balance.bulk_delegate, tasks, "stand-in", **options)
            try:
                reached = (True if service_delay else
                           plan.wait_for_active(target, future) if target is not None else None)
                if observe_before_release is not None:
                    observe_before_release()
            finally:
                plan.release_wave.set()
            if capture_error:
                try:
                    results = future.result(timeout=TEST_WAIT_SECONDS * TEST_DEADLINE_SECONDS)
                except BaseException as error:
                    results = error
            else:
                results = future.result(timeout=TEST_WAIT_SECONDS * TEST_DEADLINE_SECONDS)
    return plan, reached, results, time.monotonic() - start


def test_large_and_unlimited_plans_exceed_old_width():
    for capacity in (LARGE_PLAN_CAPACITY, None):
        plan, reached, results, elapsed = run_stand_in_plan(
            capacity, target=TARGET_ABOVE_OLD_WIDTH)
        assert reached, ((capacity, plan.peak), (('reached', reached),))
        assert plan.peak > OLD_FAN_WIDTH, (('plan.peak', plan.peak), ('OLD_FAN_WIDTH', OLD_FAN_WIDTH),)
        assert len(results) == TASK_COUNT, (('len(results)', len(results)), ('TASK_COUNT', TASK_COUNT),)
        assert all(row["text"] for row in results), (('all(row["text"] for row in results)', all(row["text"] for row in results)),)
        assert sorted(plan.sent) == sorted(f"item-{index}" for index in range(TASK_COUNT)), (('sorted(plan.sent)', sorted(plan.sent)), ('sorted(f"item-{index}" for index in range(TASK_COUNT))', sorted(f"item-{index}" for index in range(TASK_COUNT))),)
        print(f"capacity={capacity} peak={plan.peak} elapsed={elapsed:.3f}s")


def test_stand_in_throughput_record():
    records = {}
    for label, capacity in (("small", SMALL_PLAN_CAPACITY),
                            ("large", LARGE_PLAN_CAPACITY), ("unlimited", None)):
        plan, _, results, elapsed = run_stand_in_plan(
            capacity, service_delay=SIMULATED_SERVICE_SECONDS)
        assert len(results) == TASK_COUNT and len(plan.sent) == TASK_COUNT, (('len(results)', len(results)), ('TASK_COUNT', TASK_COUNT), ('len(plan.sent)', len(plan.sent)), ('TASK_COUNT', TASK_COUNT),)
        records[label] = {"peak": plan.peak, "elapsed_s": elapsed,
                          "tasks_per_s": TASK_COUNT / elapsed}
    if path := os.environ.get("SG_BULK_WIDTH_METRICS_PATH"):
        with open(path, "w", encoding="utf-8") as output:
            json.dump(records, output)


def test_small_plan_and_saved_width():
    plan, _, results, elapsed = run_stand_in_plan(SMALL_PLAN_CAPACITY, target=SMALL_PLAN_CAPACITY)
    assert plan.peak == SMALL_PLAN_CAPACITY, (('plan.peak', plan.peak), ('SMALL_PLAN_CAPACITY', SMALL_PLAN_CAPACITY),)
    assert plan.peak_waiting <= SMALL_PLAN_CAPACITY + 1, (('plan.peak_waiting', plan.peak_waiting), ('SMALL_PLAN_CAPACITY + 1', SMALL_PLAN_CAPACITY + 1),)
    assert len(results) == TASK_COUNT and all(row["text"] for row in results), (('len(results)', len(results)), ('TASK_COUNT', TASK_COUNT), ('all(row["text"] for row in results)', all(row["text"] for row in results)),)
    print(f"capacity={SMALL_PLAN_CAPACITY} peak={plan.peak} elapsed={elapsed:.3f}s")
    plan, _, results, _ = run_stand_in_plan(None, saved_workers=SMALL_PLAN_CAPACITY,
                                            target=SMALL_PLAN_CAPACITY)
    assert plan.peak <= SMALL_PLAN_CAPACITY, (('plan.peak', plan.peak), ('SMALL_PLAN_CAPACITY', SMALL_PLAN_CAPACITY),)
    assert len(results) == TASK_COUNT and all(row["text"] for row in results), (('len(results)', len(results)), ('TASK_COUNT', TASK_COUNT), ('all(row["text"] for row in results)', all(row["text"] for row in results)),)
    plan, _, results, _ = run_stand_in_plan(None, requested_workers=SMALL_PLAN_CAPACITY,
                                            target=SMALL_PLAN_CAPACITY)
    assert plan.peak <= SMALL_PLAN_CAPACITY, (('plan.peak', plan.peak), ('SMALL_PLAN_CAPACITY', SMALL_PLAN_CAPACITY),)
    assert len(results) == TASK_COUNT and all(row["text"] for row in results), (('len(results)', len(results)), ('TASK_COUNT', TASK_COUNT), ('all(row["text"] for row in results)', all(row["text"] for row in results)),)


def test_default_chunk_does_not_cap_plan_width():
    plan, reached, results, _ = run_stand_in_plan(
        None, target=TARGET_ABOVE_OLD_CHUNK, resource_bound=TASK_COUNT)
    assert reached and plan.peak >= TARGET_ABOVE_OLD_CHUNK, (('reached', reached), ('plan.peak', plan.peak), ('TARGET_ABOVE_OLD_CHUNK', TARGET_ABOVE_OLD_CHUNK),)
    assert len(results) == TASK_COUNT, (('len(results)', len(results)), ('TASK_COUNT', TASK_COUNT),)


def test_worker_wait_does_not_start_task_deadline():
    clocks = []
    constructed = threading.Event()
    release_coordinator = threading.Event()
    worker_started = threading.Event()
    release_worker = threading.Event()
    acquire_started = threading.Event()
    release_acquire = threading.Event()
    original_clock = lane_balance.FanAdmissionClock
    original_acquire = StandInPlan.acquire

    class RecordedFanAdmissionClock(original_clock):
        def __init__(self, indices, **kwargs):
            if "start_on_worker" not in inspect.signature(original_clock).parameters:
                kwargs.pop("start_on_worker", None)
            super().__init__(indices, **kwargs)
            clocks.append(self)
            if len(clocks) == 1:
                constructed.set()
                assert (coordinator_released := release_coordinator.wait(scaled_test_hang_guard_seconds())), (len(clocks), (('release_coordinator.wait(scaled_test_hang_guard_seconds())', coordinator_released),))

        def begin_worker_admission(self):
            super().begin_worker_admission()
            if self is clocks[BULK_FIRST_TASK_INDEX]:
                worker_started.set()
                assert (worker_released := release_worker.wait(scaled_test_hang_guard_seconds())), (worker_released, True)

    def pause_first_acquire(self, *args, **kwargs):
        from spendguard.generate.execution import execution_accessors

        if execution_accessors.bulk_budget_task_index_context.get() == BULK_FIRST_TASK_INDEX:
            acquire_started.set()
            assert (acquire_released := release_acquire.wait(scaled_test_hang_guard_seconds())), (acquire_released, True)
        return original_acquire(self, *args, **kwargs)

    before_worker = []
    before_acquire = []
    during_acquire = []
    observer_failures = []

    def inspect_paused_coordinator():
        try:
            assert (clock_constructed := constructed.wait(scaled_test_hang_guard_seconds())), (len(clocks), (('constructed.wait(scaled_test_hang_guard_seconds())', clock_constructed),))
            before_worker.append((clocks[BULK_FIRST_TASK_INDEX].started,
                                  clocks[BULK_FIRST_TASK_INDEX].expired(BULK_FIRST_TASK_INDEX)))
            release_coordinator.set()
            if before_worker != [(None, None)]:
                return
            assert (worker_observed := worker_started.wait(scaled_test_hang_guard_seconds())), (worker_observed, True)
            before_acquire.append((clocks[BULK_FIRST_TASK_INDEX].started is not None,
                                   clocks[BULK_FIRST_TASK_INDEX].admitted_at(BULK_FIRST_TASK_INDEX)))
            release_worker.set()
            assert (acquire_observed := acquire_started.wait(scaled_test_hang_guard_seconds())), (acquire_observed, True)
            during_acquire.append((clocks[BULK_FIRST_TASK_INDEX].started is not None,
                                    clocks[BULK_FIRST_TASK_INDEX].admitted_at(BULK_FIRST_TASK_INDEX)))
        except BaseException as error:
            observer_failures.append(error)
        finally:
            release_coordinator.set()
            release_worker.set()
            release_acquire.set()

    observer = threading.Thread(target=inspect_paused_coordinator)
    observer.start()
    try:
        with patch.object(lane_balance, "FanAdmissionClock", RecordedFanAdmissionClock), \
                patch.object(StandInPlan, "acquire", pause_first_acquire):
            plan, reached, results, _ = run_stand_in_plan(
                SMALL_PLAN_CAPACITY, target=SMALL_PLAN_CAPACITY)
    finally:
        release_coordinator.set()
        release_worker.set()
        release_acquire.set()
        observer.join(scaled_test_hang_guard_seconds())
    assert not observer.is_alive(), (observer.is_alive(), (('observer.is_alive()', observer.is_alive()),))
    assert not observer_failures, (observer_failures, [])
    assert before_worker == [(None, None)], (before_worker, (('before_worker', before_worker), ('[(None, None)]', [(None, None)]),))
    assert before_acquire == [(True, None)], (before_acquire, [(True, None)])
    assert during_acquire == [(True, None)], (during_acquire, [(True, None)])
    assert reached, ((reached, plan.peak), (('reached', reached),))
    assert len(results) == TASK_COUNT and len(plan.sent) == TASK_COUNT, ((len(results), len(plan.sent), TASK_COUNT), (('len(results)', len(results)), ('TASK_COUNT', TASK_COUNT), ('len(plan.sent)', len(plan.sent)), ('TASK_COUNT', TASK_COUNT),))


def test_large_job_respects_measured_thread_bound():
    plan, _, results, _ = run_stand_in_plan(
        LARGE_PLAN_CAPACITY, task_count=LARGE_JOB_TASK_COUNT,
        target=LARGE_PLAN_CAPACITY, resource_bound=SIMULATED_RESOURCE_THREAD_BOUND)
    assert plan.peak <= SIMULATED_RESOURCE_THREAD_BOUND, (('plan.peak', plan.peak), ('SIMULATED_RESOURCE_THREAD_BOUND', SIMULATED_RESOURCE_THREAD_BOUND),)
    assert len(results) == LARGE_JOB_TASK_COUNT, (('len(results)', len(results)), ('LARGE_JOB_TASK_COUNT', LARGE_JOB_TASK_COUNT),)
    assert len(set(plan.sent)) == LARGE_JOB_TASK_COUNT, (('len(set(plan.sent))', len(set(plan.sent))), ('LARGE_JOB_TASK_COUNT', LARGE_JOB_TASK_COUNT),)


def test_paid_send_uses_legacy_ceiling_while_plan_grows():
    plan, reached, results, _ = run_stand_in_plan(
        None, paid=True, target=TARGET_ABOVE_OLD_WIDTH)
    assert reached and plan.peak > OLD_FAN_WIDTH, ((plan.peak, plan.paid_peak, len(plan.sent), results[:1]), (('reached', reached), ('plan.peak', plan.peak), ('OLD_FAN_WIDTH', OLD_FAN_WIDTH),))
    assert plan.paid_peak <= OLD_FAN_WIDTH, (('plan.paid_peak', plan.paid_peak), ('OLD_FAN_WIDTH', OLD_FAN_WIDTH),)
    assert len(results) == TASK_COUNT and all(row["text"] for row in results), (('len(results)', len(results)), ('TASK_COUNT', TASK_COUNT), ('all(row["text"] for row in results)', all(row["text"] for row in results)),)


def test_free_plan_keeps_its_width_when_paid_fallback_is_allowed():
    plan, reached, results, _ = run_stand_in_plan(
        None, permit_paid_fallback=True, target=TARGET_ABOVE_OLD_WIDTH)
    assert reached and plan.peak > OLD_FAN_WIDTH, (('reached', reached), ('plan.peak', plan.peak), ('OLD_FAN_WIDTH', OLD_FAN_WIDTH),)
    assert plan.paid_peak == 0, (('plan.paid_peak', plan.paid_peak), ('0', 0),)
    assert len(results) == TASK_COUNT and all(row["text"] for row in results), (('len(results)', len(results)), ('TASK_COUNT', TASK_COUNT), ('all(row["text"] for row in results)', all(row["text"] for row in results)),)


def test_queue_lease_width_tracks_live_plan_evidence():
    capacities = {"small": SMALL_PLAN_CAPACITY, "large": LARGE_PLAN_CAPACITY, "unknown": None}
    with patch.object(lane_balance, "_bulk_arms", side_effect=lambda intent: [(intent, "model")]), \
         patch.object(lane_balance, "measured_bulk_thread_bound",
                      return_value=SIMULATED_RESOURCE_THREAD_BOUND), \
         patch.object(dispatch, "_configured_lane_capacity", return_value=None), \
         patch.object(dispatch, "_lane_window_current",
                      side_effect=lambda key, chosen: capacities[key.split(":", 1)[1]]):
        width = lane_balance.queue_plan_drain_width({"small": TASK_COUNT}, dispatch, {})
        assert width <= SMALL_PLAN_CAPACITY + KNOWN_PLAN_PROBE_SLOTS, (('width', width), ('SMALL_PLAN_CAPACITY + KNOWN_PLAN_PROBE_SLOTS', SMALL_PLAN_CAPACITY + KNOWN_PLAN_PROBE_SLOTS),)
        width = lane_balance.queue_plan_drain_width({"large": TASK_COUNT}, dispatch, {})
        assert width > OLD_FAN_WIDTH, (('width', width), ('OLD_FAN_WIDTH', OLD_FAN_WIDTH),)
        width = lane_balance.queue_plan_drain_width({"unknown": TASK_COUNT}, dispatch,
                                                  {"unknown": LARGE_PLAN_CAPACITY})
        assert width > OLD_FAN_WIDTH, (('width', width), ('OLD_FAN_WIDTH', OLD_FAN_WIDTH),)
        assert width <= SIMULATED_RESOURCE_THREAD_BOUND, (('width', width), ('SIMULATED_RESOURCE_THREAD_BOUND', SIMULATED_RESOURCE_THREAD_BOUND),)


def test_admission_bound_uses_rolling_width():
    observed_window_sizes = []
    original_bound = lane_balance._bulk_fan_coordinator_bound_s

    def record_bound(deadline_s, task_count, worker_count):
        observed_window_sizes.append(task_count)
        return original_bound(deadline_s, task_count, worker_count)

    with patch.object(lane_balance, "_bulk_fan_coordinator_bound_s", side_effect=record_bound):
        _, _, rows, _ = run_stand_in_plan(LARGE_PLAN_CAPACITY)
    assert all(row.get("text") for row in rows), (('all(row.get("text") for row in rows)', all(row.get("text") for row in rows)),)
    assert observed_window_sizes and max(observed_window_sizes) <= LARGE_PLAN_CAPACITY + KNOWN_PLAN_PROBE_SLOTS, (('observed_window_sizes', observed_window_sizes), ('max(observed_window_sizes)', max(observed_window_sizes)), ('LARGE_PLAN_CAPACITY + KNOWN_PLAN_PROBE_SLOTS', LARGE_PLAN_CAPACITY + KNOWN_PLAN_PROBE_SLOTS),)


def test_default_window_budget_counts_paid_sends():
    plan, _, rows, _ = run_stand_in_plan(
        None, paid=True, budget_usd=CAP_IN_CALLS * PAID_CALL_COST)
    spent = sum(row.get("cost") or 0 for row in rows)
    exhausted = [row for row in rows if row.get("reason") == "budget_exhausted"]
    assert spent <= CAP_IN_CALLS * PAID_CALL_COST + plan.paid_peak * PAID_CALL_COST, (('spent', spent), ('CAP_IN_CALLS * PAID_CALL_COST + plan.paid_peak * PAID_CALL_COST', CAP_IN_CALLS * PAID_CALL_COST + plan.paid_peak * PAID_CALL_COST),)
    assert len(exhausted) == TASK_COUNT - len(plan.paid_sent), ((
        len(exhausted), len(plan.paid_sent),
        [(row.get("reason"), row.get("error")) for row in rows if not row.get("text")][:3]), (('len(exhausted)', len(exhausted)), ('TASK_COUNT - len(plan.paid_sent)', TASK_COUNT - len(plan.paid_sent)),))
    assert exhausted, (('exhausted', exhausted),)


def test_default_window_budget_does_not_charge_plan():
    plan, _, rows, _ = run_stand_in_plan(
        None, budget_usd=CAP_IN_CALLS * PAID_CALL_COST)
    assert len(plan.sent) == TASK_COUNT, (('len(plan.sent)', len(plan.sent)), ('TASK_COUNT', TASK_COUNT),)
    assert all(row.get("text") for row in rows), (('all(row.get("text") for row in rows)', all(row.get("text") for row in rows)),)


def test_large_fan_requires_per_task_checkpoint_and_resumes():
    try:
        lane_balance.bulk_delegate([f"item-{index}" for index in range(RESUME_JOB_TASKS)],
                                   "stand-in", refuse_billed=True)
    except lane_balance.BulkResilienceRefused as error:
        assert "no checkpoint" in str(error), (('"no checkpoint"', "no checkpoint"), ('str(error)', str(error)),)
    else:
        raise AssertionError("large fan without checkpoint was accepted")
    with tempfile.TemporaryDirectory() as scratch:
        checkpoint = os.path.join(scratch, "results.jsonl")
        settled = set()

        def stop_after_half(index, row):
            settled.add(row["text"])
            if len(settled) == STOP_AFTER_SETTLEMENT:
                raise KeyboardInterrupt("intentional coordinator stop")

        first, _, error, _ = run_stand_in_plan(
            LARGE_PLAN_CAPACITY, task_count=RESUME_JOB_TASKS,
            checkpoint=checkpoint, chunk_size=RESUME_JOB_TASKS, force=False, settled_result_callback=stop_after_half,
            capture_error=True, skip_bulk_gate=True)
        assert isinstance(error, KeyboardInterrupt), (repr(error), (('isinstance(error, KeyboardInterrupt)', isinstance(error, KeyboardInterrupt)),))
        assert len(settled) == STOP_AFTER_SETTLEMENT, ((len(settled), repr(error), len(first.sent)), (('len(settled)', len(settled)), ('STOP_AFTER_SETTLEMENT', STOP_AFTER_SETTLEMENT),))
        second, _, rows, _ = run_stand_in_plan(
            LARGE_PLAN_CAPACITY, task_count=RESUME_JOB_TASKS,
            checkpoint=checkpoint, chunk_size=RESUME_JOB_TASKS, force=False, skip_bulk_gate=True)
        assert not settled.intersection(second.sent), (('settled.intersection(second.sent)', settled.intersection(second.sent)),)
        assert len(rows) == RESUME_JOB_TASKS and all(row.get("text") for row in rows), (('len(rows)', len(rows)), ('RESUME_JOB_TASKS', RESUME_JOB_TASKS), ('all(row.get("text") for row in rows)', all(row.get("text") for row in rows)),)


if __name__ == "__main__":
    test_stand_in_throughput_record()
    test_large_and_unlimited_plans_exceed_old_width()
    test_small_plan_and_saved_width()
    test_default_chunk_does_not_cap_plan_width()
    test_worker_wait_does_not_start_task_deadline()
    test_large_job_respects_measured_thread_bound()
    test_paid_send_uses_legacy_ceiling_while_plan_grows()
    test_free_plan_keeps_its_width_when_paid_fallback_is_allowed()
    test_queue_lease_width_tracks_live_plan_evidence()
    test_admission_bound_uses_rolling_width()
    test_default_window_budget_counts_paid_sends()
    test_default_window_budget_does_not_charge_plan()
    test_large_fan_requires_per_task_checkpoint_and_resumes()
