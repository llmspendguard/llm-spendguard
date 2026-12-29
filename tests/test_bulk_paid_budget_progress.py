"""A paid dollar ceiling admits priced peers and cannot retain a dead worker's place."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-bulk-budget-progress-")

import base64
import inspect
import threading
import time
from contextlib import ExitStack
from unittest.mock import patch
from types import SimpleNamespace

from spendguard.manage.token_operations import dispatch
from spendguard.manage.routing import lane_balance
from spendguard.generate.execution import execution_accessors


TASK_COUNT = 8
TRIAL_TASK_COUNT = 72
TRIAL_CONCURRENT_SENDS = 24
EXPECTED_CONCURRENT_SENDS = TASK_COUNT
WAIT_BOUND_S = 5
TRIAL_WAIT_BOUND_S = 30
CALL_DEADLINE_S = 1
NORMAL_DEADLINE_S = 10
TRIAL_DEADLINE_S = 30
FAR_ABOVE_COST_CAP_USD = 5.0
TERMINAL_ESTIMATE_USD = 0.0001
TERMINAL_CALL_COST_USD = 0.0001
TERMINAL_EVENT_BOUND_S = 30
TERMINAL_ADMISSION_DEADLINE_S = 120
KNOWN_MODEL = "openai:gpt-6-luna"
UNKNOWN_MODEL = "openai:unlisted-budget-test-model"
INTENT = "bulk-budget-progress-test"
IMAGE_PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00\x00\x00\x01" * 2
IMAGE_DATA_URL = "data:image/png;base64," + base64.b64encode(IMAGE_PNG_HEADER).decode()
PAID_REQUEST_FLAG = "paid_provider_request" in inspect.signature(
    execution_accessors.admit_prepared_provider_call).parameters


def run_budget_progress_case(*, cap=None, images=False, unknown=False, hung=False,
                             expected_sends=EXPECTED_CONCURRENT_SENDS, call_cost=0.0001,
                             settled_before_release=None, task_count=TASK_COUNT,
                             deadline_s=NORMAL_DEADLINE_S, wait_bound_s=WAIT_BOUND_S):
    tasks = [f"task-{index}" for index in range(task_count)]
    condition = threading.Condition()
    release = threading.Event()
    hanging_release = threading.Event()
    active = peak = 0
    sent = []
    outcome = []

    def provider(model, task):
        nonlocal active, peak
        with condition:
            active += 1
            peak = max(peak, active)
            sent.append(task)
            condition.notify_all()
        try:
            if hung and task == tasks[0]:
                hanging_release.wait(wait_bound_s * deadline_s)
            else:
                release.wait(wait_bound_s * deadline_s)
            return {"text": task, "cost": call_cost, "model": model.split(":", 1)[-1], "billed": True}
        finally:
            with condition:
                active -= 1
                condition.notify_all()

    def resolve(model, task, **kwargs):
        flag = {"paid_provider_request": True} if PAID_REQUEST_FLAG else {}
        return execution_accessors.admit_prepared_provider_call(provider, model, task, **flag)

    def perform():
        options = {"force": True, "deadline_s": CALL_DEADLINE_S if hung else deadline_s,
                   "model_for": (lambda task: UNKNOWN_MODEL if unknown and task == tasks[0] else KNOWN_MODEL),
                   "metered_only": True}
        if images:
            options["images_for"] = lambda task: [IMAGE_DATA_URL]
        if cap is not None:
            options["budget_usd"] = cap
        if settled_before_release is not None:
            options["settled_result_callback"] = lambda index, row: (
                settled_before_release.set() if index == 0 and row.get("reason") == "estimate_unavailable" else None)
        outcome.append(lane_balance.bulk_delegate(tasks, INTENT, **options))

    with ExitStack() as stack:
        stack.enter_context(patch.object(lane_balance, "require_lane_bulk_gate"))
        stack.enter_context(patch.object(dispatch, "acquire_or_none", return_value=0.0))
        stack.enter_context(patch.object(dispatch, "release"))
        stack.enter_context(patch.object(execution_accessors, "resolve_call", side_effect=resolve))
        worker = threading.Thread(target=perform, daemon=True)
        worker.start()
        try:
            with condition:
                reached = condition.wait_for(lambda: peak >= expected_sends,
                                             timeout=wait_bound_s)
            if settled_before_release is not None:
                reached = settled_before_release.wait(wait_bound_s) and reached
            release.set()
            worker.join(wait_bound_s)
            finished = not worker.is_alive()
        finally:
            release.set()
            hanging_release.set()
            worker.join(wait_bound_s)
    return reached, peak, finished, sent, outcome


def test_far_cap_matches_uncapped_paid_width():
    trial = {"task_count": TRIAL_TASK_COUNT, "expected_sends": TRIAL_CONCURRENT_SENDS,
             "deadline_s": TRIAL_DEADLINE_S, "wait_bound_s": TRIAL_WAIT_BOUND_S}
    uncapped = run_budget_progress_case(**trial)
    capped = run_budget_progress_case(cap=FAR_ABOVE_COST_CAP_USD, **trial)
    assert uncapped[0] and capped[0], (uncapped[1], capped[1])
    assert capped[1] == uncapped[1], (uncapped[1], capped[1])
    assert capped[2] and len(capped[3]) == TRIAL_TASK_COUNT
    assert len(capped[4][0]) == TRIAL_TASK_COUNT
    assert all(row.get("text") is not None for row in capped[4][0])


def test_far_cap_matches_uncapped_image_width():
    uncapped = run_budget_progress_case(images=True)
    capped = run_budget_progress_case(cap=FAR_ABOVE_COST_CAP_USD, images=True)
    assert uncapped[0] and capped[0], (uncapped[1], capped[1])
    assert capped[1] == uncapped[1], (uncapped[1], capped[1])


def test_unknown_price_does_not_serialise_known_peers():
    reached, peak, finished, sent, outcome = run_budget_progress_case(
        cap=FAR_ABOVE_COST_CAP_USD, unknown=True)
    assert reached, peak
    assert finished and len(sent) == TASK_COUNT and len(outcome[0]) == TASK_COUNT, (
        finished, sent, [(row.get("reason"), row.get("error")) for row in outcome[0]] if outcome else None)


def test_unpriceable_task_is_named_without_holding_known_peers():
    from spendguard.store.reference_data import pricing

    unpriceable_settled = threading.Event()
    real_quote = pricing.realtime_cost
    real_bound = pricing.price_or_estimated_bound

    def quote(model, *args, **kwargs):
        return None if model == UNKNOWN_MODEL else real_quote(model, *args, **kwargs)

    def bound(model, *args, **kwargs):
        if model == UNKNOWN_MODEL:
            raise KeyError(model)
        return real_bound(model, *args, **kwargs)

    with patch.object(pricing, "realtime_cost", side_effect=quote), \
         patch.object(pricing, "price_or_estimated_bound", side_effect=bound):
        reached, peak, finished, sent, outcome = run_budget_progress_case(
            cap=FAR_ABOVE_COST_CAP_USD, unknown=True, expected_sends=TASK_COUNT - 1,
            settled_before_release=unpriceable_settled)
    assert reached and finished, (peak, sent)
    assert len(sent) == TASK_COUNT - 1 and len(outcome[0]) == TASK_COUNT
    assert outcome[0][0]["reason"] == "estimate_unavailable", outcome[0][0]


def test_timed_out_paid_call_does_not_hold_job():
    reached, peak, finished, sent, outcome = run_budget_progress_case(
        cap=FAR_ABOVE_COST_CAP_USD, hung=True, task_count=TRIAL_TASK_COUNT,
        expected_sends=TRIAL_CONCURRENT_SENDS, wait_bound_s=TRIAL_WAIT_BOUND_S)
    assert reached, (peak, sent)
    assert finished, (peak, sent)
    assert len(outcome[0]) == TRIAL_TASK_COUNT
    assert any(row["reason"] == "past_grace" for row in outcome[0])


def test_cap_stops_after_paid_spend_is_known():
    from spendguard.store.reference_data import pricing
    from spendguard.analyze.cost_estimation import provider_tokens

    output_tokens, _ = lane_balance.resolve_bulk_output_token_estimate(INTENT)
    provider, model = KNOWN_MODEL.split(":", 1)
    input_tokens = provider_tokens.count_text("task-0", provider=provider, model=KNOWN_MODEL)
    estimate = pricing.realtime_cost(KNOWN_MODEL, input_tokens, output_tokens, provider=provider)
    cap = estimate * 2
    reached, _, finished, sent, outcome = run_budget_progress_case(
        cap=cap, expected_sends=1, call_cost=cap)
    assert reached and finished
    assert len(sent) < TASK_COUNT, sent
    assert any(row.get("reason") == "budget_exhausted" for row in outcome[0])


def test_cancelled_paid_slot_releases_unsent_estimate():
    class UnavailableSlot:
        def acquire(self, **kwargs):
            return False

    released = []
    ticket = {"estimate": 1.0, "sent": False}
    deadline = SimpleNamespace(admission_deadline=time.monotonic() + WAIT_BOUND_S)
    context = execution_accessors.bulk_fan_admission_context.set((None, None, deadline))
    try:
        try:
            lane_balance.limit_bulk_paid_provider_send(
                UnavailableSlot(), lambda: ticket, released.append, lambda: None)
        except Exception as error:
            assert getattr(error, "reason", None) == "dispatch_saturated"
        else:
            raise AssertionError("a cancelled slot sent a provider call")
    finally:
        execution_accessors.bulk_fan_admission_context.reset(context)
    assert released == [ticket] and not ticket["sent"]


def test_pre_send_refusal_releases_estimate_and_post_send_refusal_keeps_it():
    from spendguard.manage.admission import SpendGateRefused

    released = []
    tickets = []

    def reserve():
        ticket = {"estimate": 1.0, "sent": False}
        tickets.append(ticket)
        return ticket

    with patch.object(execution_accessors, "admit_prepared_provider_call",
                      side_effect=SpendGateRefused("pre-send refusal")):
        try:
            lane_balance.limit_bulk_paid_provider_send(None, reserve, released.append, lambda: None)
        except SpendGateRefused:
            pass
        else:
            raise AssertionError("a refusal was hidden")
    assert released == [tickets[0]] and not tickets[0]["sent"]

    def refused_provider():
        raise SpendGateRefused("sent refusal")

    try:
        lane_balance.limit_bulk_paid_provider_send(None, reserve, released.append, refused_provider)
    except SpendGateRefused:
        pass
    else:
        raise AssertionError("a sent refusal was hidden")
    assert tickets[1]["sent"] and released == [tickets[0], tickets[1]]


def test_retry_and_hedged_send_each_retain_their_own_estimate():
    tickets = []
    released = []

    def reserve():
        ticket = {"estimate": 1.0, "sent": False}
        tickets.append(ticket)
        return ticket

    def provider():
        return {"text": "sent"}

    for _ in range(2):
        assert lane_balance.limit_bulk_paid_provider_send(
            None, reserve, released.append, provider)["text"] == "sent"
    assert len(tickets) == 2 and all(ticket["sent"] for ticket in tickets)

    both_sent = threading.Barrier(2)

    def hedged_provider():
        both_sent.wait(WAIT_BOUND_S)
        return {"text": "hedged"}

    peers = [threading.Thread(target=lambda: lane_balance.limit_bulk_paid_provider_send(
        None, reserve, released.append, hedged_provider)) for _ in range(2)]
    for peer in peers:
        peer.start()
    for peer in peers:
        peer.join(WAIT_BOUND_S)
    assert not any(peer.is_alive() for peer in peers)
    assert len(tickets) == 4 and all(ticket["sent"] for ticket in tickets)
    assert not released


def test_cap_wait_releases_plan_place_before_reservation():
    entered = threading.Event()
    released = threading.Event()
    allow_reservation = threading.Event()
    outcome = []

    def reserve():
        entered.set()
        assert allow_reservation.wait(WAIT_BOUND_S)
        return None

    def call():
        context = execution_accessors.bulk_paid_plan_release_context.set(released.set)
        try:
            outcome.append(lane_balance.limit_bulk_paid_provider_send(
                None, reserve, lambda ticket: None, lambda: {"text": "sent"}))
        finally:
            execution_accessors.bulk_paid_plan_release_context.reset(context)

    try:
        worker = threading.Thread(target=call)
        worker.start()
        assert entered.wait(WAIT_BOUND_S)
        assert released.is_set(), "cap wait retained the acquired plan place"
    finally:
        allow_reservation.set()
        worker.join(WAIT_BOUND_S)
    assert outcome == [{"text": "sent"}]


def _run_terminal_budget_fan(tasks, cap, *, estimates=None, call_cost_for=None,
                             estimate_threads=None, retry=False, retry_barrier=None):
    from spendguard.store.reference_data import pricing

    finished = threading.Event()
    outcome = []
    entered = []
    failures = []
    estimate_for = estimates or (lambda input_tokens: TERMINAL_ESTIMATE_USD)

    def provider(model, prompt):
        entered.append(prompt)
        return {"text": prompt, "cost": (call_cost_for(prompt) if call_cost_for else TERMINAL_CALL_COST_USD),
                "model": model.split(":", 1)[-1], "billed": True}

    def quote(model, input_tokens, output_tokens, **kwargs):
        if estimate_threads is not None:
            estimate_threads.append((input_tokens, threading.current_thread()))
        return estimate_for(input_tokens)

    def resolve(model, prompt, **kwargs):
        flag = {"paid_provider_request": True} if PAID_REQUEST_FLAG else {}
        first = execution_accessors.admit_prepared_provider_call(provider, model, prompt, **flag)
        if retry:
            if retry_barrier is not None:
                retry_barrier.wait(TERMINAL_EVENT_BOUND_S)
            return execution_accessors.admit_prepared_provider_call(provider, model, prompt, **flag)
        return first

    def perform():
        try:
            outcome.append(lane_balance.bulk_delegate(
                tasks, INTENT, force=True, model_for=lambda task: KNOWN_MODEL,
                metered_only=True, budget_usd=cap,
                max_workers=len(tasks) if retry_barrier is not None else 1,
                deadline_s=TERMINAL_ADMISSION_DEADLINE_S))
        except BaseException as error:
            failures.append(error)
        finally:
            finished.set()

    with ExitStack() as stack:
        stack.enter_context(patch.object(lane_balance, "require_lane_bulk_gate"))
        stack.enter_context(patch.object(dispatch, "acquire_or_none", return_value=0.0))
        stack.enter_context(patch.object(dispatch, "release"))
        stack.enter_context(patch.object(execution_accessors, "resolve_call", side_effect=resolve))
        stack.enter_context(patch.object(pricing, "realtime_cost", side_effect=quote))
        worker = threading.Thread(target=perform, daemon=True)
        worker.start()
        assert finished.wait(TERMINAL_EVENT_BOUND_S), "budget fan did not reach its completion event"
        worker.join()
    assert not failures, failures
    return outcome[0], entered, worker


def _assert_terminal_budget_row(row, cap, used, estimate):
    assert row["reason"] == "budget_exhausted", row
    assert row["text"] is None and row["cost"] == 0.0 and not row["billed"], row
    assert f"cap ${cap}" in row["error"], row
    assert f"used ${used}" in row["error"], row
    assert f"estimate ${estimate}" in row["error"], row


def test_paid_cap_remainder_refuses_unstarted_peers_after_first_final_refusal():
    cap = TERMINAL_ESTIMATE_USD + TERMINAL_ESTIMATE_USD / 2
    tasks = ["first", "second", "third", "fourth"]
    rows, entered, _ = _run_terminal_budget_fan(tasks, cap)
    assert entered == tasks[:1], entered
    for row in rows[1:]:
        _assert_terminal_budget_row(row, cap, TERMINAL_CALL_COST_USD, TERMINAL_ESTIMATE_USD)


def test_paid_single_estimate_above_whole_cap_refuses_without_send():
    cap = TERMINAL_ESTIMATE_USD / 2
    rows, entered, _ = _run_terminal_budget_fan(["oversized"], cap)
    assert entered == [], entered
    _assert_terminal_budget_row(rows[0], cap, 0.0, TERMINAL_ESTIMATE_USD)


def test_paid_retry_does_not_wait_for_its_own_settlement():
    cap = TERMINAL_ESTIMATE_USD + TERMINAL_ESTIMATE_USD / 2
    rows, entered, _ = _run_terminal_budget_fan(["retry"], cap, retry=True)
    assert entered == ["retry"], entered
    _assert_terminal_budget_row(rows[0], cap, TERMINAL_ESTIMATE_USD, TERMINAL_ESTIMATE_USD)


def test_paid_two_retries_do_not_wait_for_each_other():
    cap = TERMINAL_ESTIMATE_USD * 2 + TERMINAL_ESTIMATE_USD / 2
    tasks = ["retry-a", "retry-b"]
    rows, entered, _ = _run_terminal_budget_fan(tasks, cap, retry=True,
                                                retry_barrier=threading.Barrier(len(tasks)))
    assert sorted(entered) == sorted(tasks), entered
    for row in rows:
        _assert_terminal_budget_row(row, cap, TERMINAL_ESTIMATE_USD * len(tasks), TERMINAL_ESTIMATE_USD)


def test_paid_cheaper_later_task_still_sends_after_final_refusal():
    from spendguard.analyze.cost_estimation import provider_tokens

    tasks = ["large prompt " * TASK_COUNT, "another large prompt " * TASK_COUNT,
             "small", "third large prompt " * (TASK_COUNT + 1)]
    provider = KNOWN_MODEL.split(":", 1)[0]
    token_counts = [provider_tokens.count_text(task, provider=provider, model=KNOWN_MODEL) for task in tasks]
    unit = TERMINAL_ESTIMATE_USD / token_counts[0]
    estimates = [count * unit for count in token_counts]
    assert estimates[2] < estimates[1], estimates
    cap = estimates[0] + estimates[2] + (estimates[1] - estimates[2]) / 2
    quote_threads = []
    call_costs = dict(zip(tasks, estimates))
    rows, entered, coordinator = _run_terminal_budget_fan(
        tasks, cap, estimates=lambda count: count * unit,
        call_cost_for=call_costs.__getitem__, estimate_threads=quote_threads)
    assert entered == [tasks[0], tasks[2]], entered
    _assert_terminal_budget_row(rows[1], cap, estimates[0], estimates[1])
    assert rows[2]["text"] == tasks[2] and rows[2]["cost"] == estimates[2]
    _assert_terminal_budget_row(rows[3], cap, estimates[0] + estimates[2], estimates[3])
    assert [thread for count, thread in quote_threads if count == token_counts[3]] == [coordinator]


if __name__ == "__main__":
    test_paid_cap_remainder_refuses_unstarted_peers_after_first_final_refusal()
    test_paid_single_estimate_above_whole_cap_refuses_without_send()
    test_paid_retry_does_not_wait_for_its_own_settlement()
    test_paid_two_retries_do_not_wait_for_each_other()
    test_paid_cheaper_later_task_still_sends_after_final_refusal()
    test_far_cap_matches_uncapped_paid_width()
    test_far_cap_matches_uncapped_image_width()
    test_unknown_price_does_not_serialise_known_peers()
    test_unpriceable_task_is_named_without_holding_known_peers()
    test_timed_out_paid_call_does_not_hold_job()
    test_cap_stops_after_paid_spend_is_known()
    test_cancelled_paid_slot_releases_unsent_estimate()
    test_pre_send_refusal_releases_estimate_and_post_send_refusal_keeps_it()
    test_retry_and_hedged_send_each_retain_their_own_estimate()
    test_cap_wait_releases_plan_place_before_reservation()
