"""A timed-out vendor call gives up its worker without stranding later tasks."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-bulk-lost-workers-")

import collections
import json
import tempfile
import threading
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from _runner_budget_calibration import effective_runner_budget_scale, scaled_test_hang_guard_seconds
from spendguard.manage.routing import lane_balance
from spendguard.manage.token_operations import dispatch
from spendguard.generate.execution import execution_accessors
from spendguard.store.reference_data import reference_data_accessors
from test_bulk_data_driven_width import StandInPlan, BULK_WIDTH_PRICING_PROVIDER


WORKER_COUNT = 4
TASK_COUNT = 20
SINGLE_WORKER_COUNT = 1
SINGLE_TASK_COUNT = 4
DEADLINE_SECONDS = 1
PAID_CALL_COST = 1
CAP_IN_CALLS = TASK_COUNT + WORKER_COUNT


def run_lost_worker_fan(*, worker_count=WORKER_COUNT, task_count=TASK_COUNT,
                        stuck_count=WORKER_COUNT, replacement_capacity=None,
                        paid=False, checkpoint=None, release_late=False, preserve_stuck=False):
    tasks = [f"task-{index}" for index in range(task_count)]
    plan = StandInPlan(None, paid=paid)
    plan.release_wave.set()
    hold_stuck = threading.Event()
    late_done = threading.Event()
    sent = []
    completed = []
    callbacks = []
    lock = threading.Lock()
    capacity_checks = []
    remaining_replacement_workers = worker_count if replacement_capacity is None else replacement_capacity

    def available_threads(count, *, minimum=1):
        nonlocal remaining_replacement_workers
        if minimum:
            return worker_count
        with lock:
            replacement_workers_granted = min(count, remaining_replacement_workers)
            remaining_replacement_workers -= replacement_workers_granted
            capacity_checks.append((count, replacement_workers_granted))
            return replacement_workers_granted

    def provider_reply(model, task):
        with lock:
            sent.append(task)
        if int(task.split("-")[-1]) < stuck_count:
            assert hold_stuck.wait(scaled_test_hang_guard_seconds() * DEADLINE_SECONDS * TASK_COUNT)
        with lock:
            completed.append(task)
            if len(completed) == task_count:
                late_done.set()
        return {"text": task, "cost": PAID_CALL_COST if paid else 0,
                "model": model.split(":", 1)[-1]}

    def paid_reply(model, task):
        with plan.condition:
            plan.paid_sent.append(task)
            plan.condition.notify_all()
        return provider_reply(model, task)

    def lane_reply(model, task, **kwargs):
        assert execution_accessors.bulk_fan_admission_context.get()[1]()
        return provider_reply(model, task)

    plan.paid_call = paid_reply
    with ExitStack() as stack:
        stack.enter_context(patch.object(lane_balance, "_bulk_arms", return_value=[("plan", "model")]))
        stack.enter_context(patch.object(lane_balance, "measured_bulk_thread_bound", side_effect=available_threads))
        stack.enter_context(patch.object(dispatch, "_configured_lane_capacity", return_value=worker_count))
        stack.enter_context(patch.object(dispatch, "_lane_window_current", return_value=worker_count))
        stack.enter_context(patch.object(dispatch, "lane_free", return_value=worker_count))
        stack.enter_context(patch.object(dispatch, "acquire_or_none", side_effect=plan.acquire))
        stack.enter_context(patch.object(dispatch, "release", side_effect=plan.release))
        stack.enter_context(patch.object(reference_data_accessors, "resolve_lane_provider", return_value=BULK_WIDTH_PRICING_PROVIDER))
        stack.enter_context(patch.object(execution_accessors, "resolve__lane_cooling", return_value=False))
        stack.enter_context(patch.object(execution_accessors, "resolve_call",
                                   side_effect=plan.call if paid else lane_reply))
        try:
            rows = lane_balance.bulk_delegate(
                tasks, "lost-worker-proof", force=True, max_workers=worker_count,
                chunk_size=task_count, deadline_s=DEADLINE_SECONDS * effective_runner_budget_scale(),
                refuse_billed=not paid, budget_usd=CAP_IN_CALLS * PAID_CALL_COST if paid else None,
                checkpoint=str(checkpoint) if checkpoint else None,
                settled_result_callback=lambda index, row: callbacks.append(index))
            if release_late:
                hold_stuck.set()
                assert late_done.wait(scaled_test_hang_guard_seconds())
            return rows, sent, completed, callbacks, capacity_checks
        finally:
            if not preserve_stuck:
                hold_stuck.set()


def test_all_workers_stuck_are_replaced_without_duplicate_sends():
    rows, sent, _, callbacks, capacity_checks = run_lost_worker_fan()
    assert [row.get("reason") for row in rows[:WORKER_COUNT]] == ["past_grace"] * WORKER_COUNT
    assert all(row.get("text") for row in rows[WORKER_COUNT:]), rows
    assert collections.Counter(sent) == collections.Counter(f"task-{i}" for i in range(TASK_COUNT))
    assert collections.Counter(callbacks) == collections.Counter(range(TASK_COUNT))
    assert capacity_checks


def test_replacements_can_also_stick_and_capacity_refusal_names_them():
    rows, sent, _, callbacks, _ = run_lost_worker_fan(
        task_count=WORKER_COUNT * 3, stuck_count=WORKER_COUNT * 2,
        replacement_capacity=WORKER_COUNT)
    assert [row.get("reason") for row in rows[:WORKER_COUNT * 2]] == ["past_grace"] * (WORKER_COUNT * 2)
    assert all(row.get("reason") == "worker_capacity_exhausted" for row in rows[WORKER_COUNT * 2:])
    assert all(row["stuck_calls"] == list(range(WORKER_COUNT * 2)) for row in rows[WORKER_COUNT * 2:])
    assert len(sent) == WORKER_COUNT * 2
    assert collections.Counter(callbacks) == collections.Counter(range(WORKER_COUNT * 3))


def test_replacements_are_granted_when_stuck_calls_end_one_by_one():
    rows, sent, _, callbacks, capacity_checks = run_lost_worker_fan(
        worker_count=SINGLE_WORKER_COUNT, task_count=WORKER_COUNT + SINGLE_TASK_COUNT,
        stuck_count=WORKER_COUNT, replacement_capacity=WORKER_COUNT - SINGLE_WORKER_COUNT)
    assert [row.get("reason") for row in rows[:WORKER_COUNT]] == ["past_grace"] * WORKER_COUNT
    assert all(row.get("reason") == "worker_capacity_exhausted" for row in rows[WORKER_COUNT:])
    assert all(row["stuck_calls"] == list(range(WORKER_COUNT)) for row in rows[WORKER_COUNT:])
    assert len(sent) == WORKER_COUNT
    assert collections.Counter(callbacks) == collections.Counter(range(WORKER_COUNT + SINGLE_TASK_COUNT))
    assert sum(replacement_workers_granted for _, replacement_workers_granted in capacity_checks) == WORKER_COUNT - SINGLE_WORKER_COUNT
    assert len([replacement_workers_granted for _, replacement_workers_granted in capacity_checks
                if replacement_workers_granted]) == WORKER_COUNT - SINGLE_WORKER_COUNT


def test_single_lost_worker_is_replaced():
    rows, sent, _, _, _ = run_lost_worker_fan(
        worker_count=SINGLE_WORKER_COUNT, task_count=SINGLE_TASK_COUNT, stuck_count=SINGLE_WORKER_COUNT)
    assert rows[0]["reason"] == "past_grace"
    assert all(row.get("text") for row in rows[SINGLE_WORKER_COUNT:]), rows
    assert collections.Counter(sent) == collections.Counter(f"task-{i}" for i in range(SINGLE_TASK_COUNT))


def test_late_paid_answer_after_replacement_and_checkpoint_resume():
    with tempfile.TemporaryDirectory() as directory:
        checkpoint = Path(directory) / "results.jsonl"
        rows, sent, completed, callbacks, _ = run_lost_worker_fan(
            paid=True, checkpoint=checkpoint, release_late=True)
        assert [row.get("reason") for row in rows[:WORKER_COUNT]] == ["past_grace"] * WORKER_COUNT
        assert all(row.get("text") for row in rows[WORKER_COUNT:]), rows
        assert collections.Counter(sent) == collections.Counter(f"task-{i}" for i in range(TASK_COUNT))
        assert collections.Counter(completed) == collections.Counter(sent)
        assert collections.Counter(callbacks) == collections.Counter(range(TASK_COUNT))
        journal = [json.loads(line) for line in checkpoint.read_text().splitlines()]
        assert len(journal) == TASK_COUNT
        resumed, second_sent, _, _, _ = run_lost_worker_fan(paid=True, checkpoint=checkpoint)
        assert resumed == rows
        assert second_sent == []


def test_process_can_exit_with_lost_workers_still_running():
    rows, sent, completed, _, _ = run_lost_worker_fan(
        worker_count=SINGLE_WORKER_COUNT, task_count=SINGLE_TASK_COUNT,
        stuck_count=SINGLE_WORKER_COUNT, preserve_stuck=True)
    assert rows[0]["reason"] == "past_grace"
    assert len(sent) == SINGLE_TASK_COUNT
    assert "task-0" not in completed


if __name__ == "__main__":
    test_all_workers_stuck_are_replaced_without_duplicate_sends()
    test_replacements_can_also_stick_and_capacity_refusal_names_them()
    test_replacements_are_granted_when_stuck_calls_end_one_by_one()
    test_single_lost_worker_is_replaced()
    test_late_paid_answer_after_replacement_and_checkpoint_resume()
    test_process_can_exit_with_lost_workers_still_running()
