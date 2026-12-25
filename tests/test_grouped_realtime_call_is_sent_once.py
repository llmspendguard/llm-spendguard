"""A grouped realtime call is sent once, waits as long as its caller allows, and is sent again only with permission.

Calls that share a shape are grouped by the storm coalescer. A stand-in provider client replaces the vendor SDK class, so
the whole product path runs (adapters.call -> storm route -> coalescer -> governed re-entry -> provider attempt) and sends
are counted where the provider would bill them. The stand-in books each completed reply through the real spend recorder.
The clock is the real one plus an offset that only the stand-in moves, so a 200 second reply takes no real time and no
case depends on how fast the machine is. No network and no model call.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-grouped-realtime-sent-once-")
import os
import sys
import threading
import time
from types import SimpleNamespace
from concurrent.futures import TimeoutError as FutureTimeoutError
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
os.environ["SPENDGUARD_DISPATCH_MANAGE_ALL"] = "1"
os.environ["SPENDGUARD_DISPATCH_RPM_ANTHROPIC"] = "2400"
os.environ["SPENDGUARD_STORM_COALESCE"] = "1"
os.environ["ANTHROPIC_API_KEY"] = "stand-in-key"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import anthropic  # noqa: E402
import spendguard  # noqa: E402

spendguard.require = lambda: None
from spendguard.generate.execution import adapters, submit  # noqa: E402
from spendguard.generate.spend_capture import realtime_spend_recorder  # noqa: E402
from spendguard.manage.token_operations import storm_coalescer, storm_realtime_wait, storm_route  # noqa: E402
from spendguard.manage.token_operations.storm_coalescer import StormCoalescer  # noqa: E402
from spendguard.store.call_corpus import call_corpus_accessors, calls  # noqa: E402

GROUPED_MODEL = "anthropic:claude-haiku-4-5"
MEASURED_FIGURE_S = 100.0      # what the measured per-model deadline says; half the slow stand-in's reply time
SLOW_REPLY_S = 200.0           # clock time the slow stand-in takes
CALLER_TIMEOUT_S = 1800.0
SHORT_CALLER_TIMEOUT_S = 100.0
STAND_IN_TOKENS = (1000, 100)  # input, output
CLOCK_CHECK_S = 0.01           # how often a coordinator wait looks at the moved clock
HANG_GUARD_S = 60.0            # real seconds; only stops a broken build from hanging, never decides a result
_real_monotonic = time.monotonic


class GroupedProviderStandIn:
    """Counts sends at the provider. `behaviours` holds one entry per realtime send; the last one repeats."""

    clock_offset_s = 0.0            # shared by every case: a clock that went back would leave admission waiting

    def __init__(self, *behaviours):
        self.behaviours, self.lock = behaviours, threading.Lock()
        self.realtime_sends, self.batch_sends = 0, 0
        self.cohort_released = threading.Event()   # the coordinator stopped looking at the cohort
        self.first_send_waiting = threading.Event()
        self.caller_gone = threading.Event()
        self.real_futures = []

    def now(self):
        return _real_monotonic() + GroupedProviderStandIn.clock_offset_s

    def client(self, **_options):
        return SimpleNamespace(messages=SimpleNamespace(stream=self.stream), close=lambda: None)

    def stream(self, **request):
        with self.lock:
            self.realtime_sends += 1
            number = self.realtime_sends
        behaviour = self.behaviours[min(number, len(self.behaviours)) - 1]
        if behaviour == "fail":
            raise RuntimeError("stand-in provider failure %d" % number)
        if behaviour in ("slow", "late"):
            GroupedProviderStandIn.clock_offset_s += SLOW_REPLY_S
            self.first_send_waiting.set()
            (self.caller_gone if behaviour == "late" else self.cohort_released).wait(HANG_GUARD_S)
        return _StandInReplyStream(request, number)

    def submit_batch(self, tasks, model, **_options):
        with self.lock:
            self.batch_sends += len(tasks)
        self.batch_ids = [task["custom_id"] for task in tasks]
        return {"batch_id": "stand-in-batch", "error": None}

    def collect_batch(self, *_args, **_options):
        return {"results": {cid: "batch reply" for cid in self.batch_ids}, "failed": {}, "not_ready": []}


class _StandInReplyStream:
    def __init__(self, request, number):
        self.request, self.number = request, number

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get_final_message(self):
        text = "reply %d" % self.number
        realtime_spend_recorder._record_rt(self.request["model"], self.request, *STAND_IN_TOKENS, output=text,
                                           finish="end_turn", provider="anthropic")
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=STAND_IN_TOKENS[0], output_tokens=STAND_IN_TOKENS[1]))


class _FutureWaitingOnTheMovedClock:
    """A coordinator's future whose wait ends when the moved clock passes the limit, not after that many real seconds."""

    def __init__(self, future, clock):
        self.future, self.clock, self.done = future, clock, future.done

    def result(self, timeout):
        limit = self.clock() + timeout
        while True:
            try:
                return self.future.result(CLOCK_CHECK_S)
            except FutureTimeoutError:
                if self.clock() >= limit:
                    raise


def grouped_ledger_rows(intent):
    rows = calls._calls_db().execute(
        "SELECT cost, outcome, disposition, disposition_reason FROM calls WHERE intent=? ORDER BY rowid", (intent,))
    return [tuple(row) for row in rows.fetchall()]


def billed_grouped_rows(intent):
    return [row for row in grouped_ledger_rows(intent) if (row[0] or 0) > 0]


def run_grouped_call(provider, intent, *, caller_leaves=False, **call_options):
    """One labelled metered call through the real grouped path; returns its result once every worker is done."""
    original_paced, original_submit = StormCoalescer._run_realtime_paced, StormCoalescer.submit_request

    def release_cohort_after_pacing(self, pend):
        try:
            return original_paced(self, pend)
        finally:
            provider.cohort_released.set()

    def submit_with_impatient_caller(self, request):
        future = original_submit(self, request)
        provider.real_futures.append(future)
        if not caller_leaves:
            return future

        def leave_once_the_deadline_passed(timeout=None):
            provider.first_send_waiting.wait(HANG_GUARD_S)
            raise TimeoutError
        return SimpleNamespace(result=leave_once_the_deadline_passed, done=lambda: False)

    def coordinate_on_the_moved_clock(future, *rest):
        return storm_realtime_wait.await_realtime_attempt(_FutureWaitingOnTheMovedClock(future, provider.now), *rest)

    storm_route.reset_registry()
    with patch.object(time, "monotonic", provider.now), \
            patch.object(anthropic, "Anthropic", provider.client), \
            patch.object(adapters, "deadline_for", lambda *a, **k: (MEASURED_FIGURE_S, "measured:model(n=9)")), \
            patch.object(submit, "submit_message_batch", provider.submit_batch), \
            patch.object(call_corpus_accessors, "resolve_collect_message_batch", provider.collect_batch), \
            patch.object(storm_coalescer, "await_realtime_attempt", coordinate_on_the_moved_clock), \
            patch.object(StormCoalescer, "_run_realtime_paced", release_cohort_after_pacing), \
            patch.object(StormCoalescer, "submit_request", submit_with_impatient_caller):
        try:
            result = adapters.call(GROUPED_MODEL, "grouped prompt", intent=intent, metered_only=True, **call_options)
            provider.caller_gone.set()
            for future in provider.real_futures:
                future.result(HANG_GUARD_S)
            for coalescer in list(storm_route._REG.values()):
                coalescer.close(wait=True, drain_timeout_s=HANG_GUARD_S)
        finally:
            provider.caller_gone.set()
            provider.cohort_released.set()
            storm_route.reset_registry()
    assert provider.real_futures, "the call was not grouped, so this case proves nothing"
    return result


def test_reply_slower_than_the_measured_figure_is_delivered_from_one_send():
    provider, intent = GroupedProviderStandIn("slow", "answer"), "test:grouped-slow-reply"
    result = run_grouped_call(provider, intent, timeout_s=CALLER_TIMEOUT_S, retries=0)
    assert provider.realtime_sends == 1, provider.realtime_sends
    assert provider.batch_sends == 0
    assert result["text"] == "reply 1" and not result.get("error"), result
    assert len(billed_grouped_rows(intent)) == 1, grouped_ledger_rows(intent)
    assert billed_grouped_rows(intent)[0][3] is None, "an in-time reply carries no lateness reason"
    assert result["requested_deadline_s"] == result["applied_deadline_s"] == CALLER_TIMEOUT_S
    assert result["deadline_basis"] == "caller_timeout"
    assert len(result["deadline_attempts"]) == 1, result["deadline_attempts"]
    assert result["deadline_attempts"][0]["timeout_s"] > SLOW_REPLY_S


def test_slow_reply_is_sent_once_whatever_the_retry_allowance():
    provider, intent = GroupedProviderStandIn("slow", "answer"), "test:grouped-slow-default-retries"
    result = run_grouped_call(provider, intent, timeout_s=CALLER_TIMEOUT_S)
    assert provider.realtime_sends == 1, provider.realtime_sends
    assert result["text"] == "reply 1", result


def test_failed_send_is_not_repeated_when_the_caller_allows_no_retry():
    for timeout in (CALLER_TIMEOUT_S, None):
        provider = GroupedProviderStandIn("fail", "answer")
        result = run_grouped_call(provider, "test:grouped-no-retry", timeout_s=timeout, retries=0)
        assert (provider.realtime_sends, provider.batch_sends) == (1, 0), (timeout, provider.realtime_sends,
                                                                           provider.batch_sends)
        assert result["text"] is None and "stand-in provider failure 1" in result["error"], result


def test_failed_send_is_repeated_once_when_the_caller_allows_one_retry():
    provider, intent = GroupedProviderStandIn("fail", "answer"), "test:grouped-one-retry"
    result = run_grouped_call(provider, intent, timeout_s=CALLER_TIMEOUT_S, retries=1)
    assert provider.realtime_sends == 2, provider.realtime_sends
    assert result["text"] == "reply 2", result
    assert len(result["deadline_attempts"]) == 2, result["deadline_attempts"]
    assert len(billed_grouped_rows(intent)) == 1

    provider = GroupedProviderStandIn("fail")
    result = run_grouped_call(provider, "test:grouped-one-retry-spent", timeout_s=CALLER_TIMEOUT_S, retries=1)
    assert provider.realtime_sends == 2, provider.realtime_sends
    assert result["text"] is None and "stand-in provider failure 2" in result["error"], result


def test_call_without_a_timeout_keeps_the_measured_budget_and_the_batch_path():
    for behaviour in ("slow", "fail"):
        provider = GroupedProviderStandIn(behaviour)
        result = run_grouped_call(provider, "test:grouped-no-timeout-" + behaviour)
        assert (provider.realtime_sends, provider.batch_sends) == (1, 1), (behaviour, provider.realtime_sends,
                                                                           provider.batch_sends)
        assert result["text"] == "batch reply" and result["served_via"] == "batch", result
        assert result["requested_deadline_s"] is None, result

    provider = GroupedProviderStandIn("answer")
    result = run_grouped_call(provider, "test:grouped-no-timeout-answer")
    assert (provider.realtime_sends, provider.batch_sends) == (1, 0), (provider.realtime_sends, provider.batch_sends, result)
    assert result["text"] == "reply 1" and result["served_via"] == "realtime", result


def test_reply_after_the_callers_deadline_is_recorded_once_with_its_reason():
    provider, intent = GroupedProviderStandIn("late", "answer"), "test:grouped-late-reply"
    result = run_grouped_call(provider, intent, caller_leaves=True, timeout_s=SHORT_CALLER_TIMEOUT_S, retries=2)
    assert (provider.realtime_sends, provider.batch_sends) == (1, 0), provider.realtime_sends
    assert result["text"] is None and result["error_type"] == "StormDeadlineExceeded", result
    billed = billed_grouped_rows(intent)
    assert len(billed) == 1, grouped_ledger_rows(intent)
    assert billed[0][3] == "reply_after_caller_deadline", billed
    caller_rows = calls._calls_db().execute(
        "SELECT cost, disposition FROM calls WHERE disposition_reason='StormDeadlineExceeded'").fetchall()
    assert [tuple(row) for row in caller_rows] == [(0.0, "failed")], "the caller's own outcome is one unbilled failed row"


if __name__ == "__main__":
    failed_cases = []
    for grouped_case in (
        test_reply_slower_than_the_measured_figure_is_delivered_from_one_send,
        test_slow_reply_is_sent_once_whatever_the_retry_allowance,
        test_failed_send_is_not_repeated_when_the_caller_allows_no_retry,
        test_failed_send_is_repeated_once_when_the_caller_allows_one_retry,
        test_call_without_a_timeout_keeps_the_measured_budget_and_the_batch_path,
        test_reply_after_the_callers_deadline_is_recorded_once_with_its_reason,
    ):
        try:
            grouped_case()
            print("  [OK]   " + grouped_case.__name__)
        except AssertionError as failure:
            failed_cases.append(grouped_case.__name__)
            print("  [RED]  %s — %s" % (grouped_case.__name__, failure))
    print("%s: test_grouped_realtime_call_is_sent_once" % ("RED" if failed_cases else "ALL GREEN"))
    sys.exit(1 if failed_cases else 0)
