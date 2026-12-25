"""Structured rejection evidence permits retry only before provider work."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-rejection-evidence-")
from unittest.mock import patch
import io
import json
import os
import threading
import time
import urllib.error
from types import SimpleNamespace

import pytest

from spendguard.generate.execution import execution_accessors, zai_exec
from spendguard.manage.token_operations import lane_recovery
from spendguard.manage.admission.spend_refusal_error import LaneRetryableRefusal
from spendguard import adapters, dispatch, lane_balance, lane_queue
from spendguard.manage.admission import admission_accessors
from spendguard.store.call_corpus import call_corpus_accessors


def adapter_clock_with_recorded_retry_wait(record_wait):
    """Replace the retry wait alone: `time.sleep` itself is shared by every thread in the process."""
    clock = {name: getattr(time, name) for name in dir(time) if not name.startswith("_")}
    return SimpleNamespace(**{**clock, "sleep": record_wait})


def sleep_on_unrelated_thread():
    """Stand in for a loaded host, where the ledger writer sleeps on its own thread mid-call."""
    unrelated = threading.Thread(target=lambda: time.sleep(0))
    unrelated.start()
    unrelated.join()


def test_rate_limit_rejection_excludes_provider_work():
    rejection = {"status_code": 429, "error_code": "1302", "error": "limited"}
    assert lane_recovery.lane_rate_limit_rejection_is_retryable(rejection)
    assert lane_recovery.lane_rate_limit_rejection_is_retryable({"status_code": 429})
    for evidence in ({"usage": {"output_tokens": 0}}, {"in_tok": 0}, {"out_tok": 1},
                     {"partial_body": True}, {"completion_bytes": b"x"}, {"text": "partial"},
                     {"status_code": 500}):
        assert not lane_recovery.lane_rate_limit_rejection_is_retryable({**rejection, **evidence})


def test_rate_limit_retry_delay_uses_header_or_jittered_backoff():
    with patch.object(lane_recovery.random, "uniform", side_effect=lambda low, high: high):
        assert lane_recovery.lane_retry_delay({"retry_after_s": 7}, 1) == 7
        assert lane_recovery.lane_retry_delay({}, 2) == (
            2 * lane_recovery.recovery_setting("backoff_s", 1.2)
            * lane_recovery.recovery_setting("backoff_multiplier", 2.0))
        assert lane_recovery.lane_retry_delay({}, 1, 2) == 4 * lane_recovery.recovery_setting("backoff_s", 1.2)
        assert lane_recovery.lane_retry_delay({}, 100000) == float("inf")


def test_zai_error_envelope_preserves_work_evidence():
    body = {"error": {"code": 1302}, "usage": {"output_tokens": 1}, "content": [{"text": "partial"}]}

    def fail_request(*args, **kwargs):
        raise urllib.error.HTTPError(zai_exec._base_url(), 429, "limited", {},
                                     io.BytesIO(json.dumps(body).encode()))

    with (patch.object(zai_exec, "_key", return_value=True),
          patch.object(execution_accessors, "admit_prepared_provider_call", side_effect=fail_request)):
        result = zai_exec.run_prompt("fixture", model="fixture", max_tokens=1, adapter_managed_retry=True)
    assert result["error_code"] == "1302"
    assert result["usage"] == body["usage"]
    assert result["partial_body"]
    assert not lane_recovery.lane_rate_limit_rejection_is_retryable(result)


def test_admitted_rejection_releases_and_reacquires_before_retry():
    calls = []
    admissions = []
    retry_delays = []
    retry_after_s = 0.1
    def record_retry_wait(delay):
        calls.append("wait")
        retry_delays.append(delay)
    def run_lane(*args, **kwargs):
        def send():
            sleep_on_unrelated_thread()
            calls.append("send")
            return ({"error": "limited", "status_code": 429, "error_code": "1302", "retry_after_s": retry_after_s}
                    if len(calls) == 1 else {"text": "served"})
        return execution_accessors.admit_prepared_provider_call(send)
    lane = SimpleNamespace(TIMEOUT_S=300, run_prompt=run_lane)
    def suspend():
        calls.append("release")
        sleep_on_unrelated_thread()
        return "slot"
    def reacquire(token, remaining):
        assert token == "slot" and remaining > 0
        calls.append("acquire")
        return True
    fan = execution_accessors.bulk_fan_admission_context.set((None, lambda: not admissions.append("admit")))
    try:
        with (patch.object(adapters, "_lane_for", return_value=("fixture-lane", lane)),
              patch.object(adapters, "_adapter_provider_already_admitted", return_value=True),
              patch.object(adapters.config, "api_key", return_value=None),
              patch.object(dispatch, "suspend_current_admission", side_effect=suspend, create=True),
              patch.object(dispatch, "reacquire_suspended_admission", side_effect=reacquire, create=True),
              patch.object(dispatch, "holding", return_value=True),
              patch.object(dispatch, "shrink_connection_window"),
              patch.object(adapters, "_lane_cool"),
              patch.object(adapters, "time", adapter_clock_with_recorded_retry_wait(record_retry_wait)),
              patch.object(call_corpus_accessors, "resolve_calls_record_call") as rows):
            result = adapters._call_once("zai:glm-5.2", "fixture", max_tokens=300, _no_sub=True, timeout_s=30)
    finally:
        execution_accessors.bulk_fan_admission_context.reset(fan)
    assert result["text"] == "served"
    assert calls == ["send", "release", "wait", "acquire", "send"]
    assert retry_delays == [retry_after_s]
    assert admissions == ["admit"]
    assert [row.kwargs.get("disposition_reason") for row in rows.call_args_list if row.kwargs.get("outcome") == "lane_failure"] == ["rate_limited"]
    assert [row.kwargs.get("outcome") for row in rows.call_args_list] == ["lane_failure", "ok"]


def test_admitted_rejection_that_cannot_fit_refuses_without_retry():
    lane = SimpleNamespace(TIMEOUT_S=300, run_prompt=lambda *a, **k: {
        "error": "limited", "status_code": 429, "retry_after_s": 60})
    with (patch.object(adapters, "_lane_for", return_value=("fixture-lane", lane)),
          patch.object(adapters, "_adapter_provider_already_admitted", return_value=True),
          patch.object(adapters.config, "api_key", return_value=None),
          patch.object(dispatch, "suspend_current_admission", create=True) as suspend,
          patch.object(dispatch, "holding", return_value=True),
          patch.object(dispatch, "shrink_connection_window"), patch.object(adapters, "_lane_cool"),
          patch.object(call_corpus_accessors, "resolve_calls_record_call")):
        with pytest.raises(LaneRetryableRefusal) as raised:
            adapters._call_once("zai:glm-5.2", "fixture", max_tokens=300, _no_sub=True, timeout_s=1)
    assert raised.value.reason == "miss:rate_limited" and raised.value.retry_after == 60
    suspend.assert_not_called()


def test_admitted_partial_429_never_retries():
    sends = []
    def run_lane(*args, **kwargs):
        sends.append(True)
        return {"error": "limited after output", "status_code": 429, "partial_body": True}
    lane = SimpleNamespace(TIMEOUT_S=300, run_prompt=run_lane)
    with (patch.object(adapters, "_lane_for", return_value=("fixture-lane", lane)),
          patch.object(adapters, "_adapter_provider_already_admitted", return_value=True),
          patch.object(adapters.config, "api_key", return_value=None),
          patch.object(dispatch, "suspend_current_admission", create=True) as suspend,
          patch.object(dispatch, "shrink_connection_window"), patch.object(adapters, "_lane_cool"),
          patch.object(call_corpus_accessors, "resolve_calls_record_call")):
        result = adapters._call_once("zai:glm-5.2", "fixture", max_tokens=300, _no_sub=True, timeout_s=10)
    assert len(sends) == 1 and result["_admitted_no_retry"]
    suspend.assert_not_called()


def test_rejection_without_dispatch_admission_refuses_retry():
    lane = SimpleNamespace(TIMEOUT_S=300, run_prompt=lambda *a, **k: {
        "error": "limited", "status_code": 429, "retry_after_s": 0})
    with (patch.object(adapters, "_lane_for", return_value=("fixture-lane", lane)),
          patch.object(adapters, "_adapter_provider_already_admitted", return_value=True),
          patch.object(adapters.config, "api_key", return_value=None),
          patch.object(dispatch, "holding", return_value=False),
          patch.object(dispatch, "suspend_current_admission", create=True) as suspend,
          patch.object(dispatch, "shrink_connection_window"), patch.object(adapters, "_lane_cool"),
          patch.object(call_corpus_accessors, "resolve_calls_record_call")):
        with pytest.raises(LaneRetryableRefusal) as raised:
            adapters._call_once("zai:glm-5.2", "fixture", max_tokens=300, _no_sub=True, timeout_s=10)
    assert raised.value.reason == "miss:rate_limited"
    suspend.assert_not_called()


def test_substitute_timeout_accounts_for_rate_limit_retry():
    observed = []
    attempts = []
    delay = 0.1
    budget = 2.0
    clock = [0.0]
    def advance_retry_clock(seconds):
        clock[0] += seconds
    def run_lane(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            return {"error": "limited", "status_code": 429, "retry_after_s": delay}
        return {"error": "unavailable", "status_code": 500}
    lane = SimpleNamespace(TIMEOUT_S=budget, run_prompt=run_lane)
    def substitute(*args, **kwargs):
        deadline_read = clock[0]
        advance_retry_clock(delay)  # The caller can be descheduled after computing the timeout.
        observed.append((deadline_read, kwargs["timeout_s"]))
        return {"text": "served", "error": None}
    with (patch.object(adapters, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=advance_retry_clock)),
          patch.object(adapters, "_lane_for", return_value=("fixture-lane", lane)),
          patch.object(adapters, "_adapter_provider_already_admitted", return_value=False),
          patch.object(adapters.config, "api_key", return_value=None),
          patch.object(dispatch, "holding", return_value=True),
          patch.object(dispatch, "suspend_current_admission", return_value="slot"),
          patch.object(dispatch, "reacquire_suspended_admission", return_value=True),
          patch.object(dispatch, "shrink_connection_window"),
          patch.object(adapters, "_lane_cool"),
          patch.object(adapters, "_authoritative_lane_auth_status", return_value={"authed": True}),
          patch.object(call_corpus_accessors, "resolve_calls_record_call"),
          patch.object(lane_balance, "quality_equivalent_free_substitutes", return_value=["gemini:fixture"]),
          patch.object(admission_accessors, "resolve__ready", return_value=True),
          patch.object(adapters, "call", side_effect=substitute)):
        result = adapters._call_once("zai:glm-5.2", "fixture", max_tokens=300, timeout_s=budget)
    assert result["text"] == "served" and len(attempts) == 2
    assert observed and observed[0][0] == pytest.approx(delay)
    assert observed[0][1] == pytest.approx(budget - observed[0][0])


def test_queue_poll_rejection_does_not_authorize_later_server_failure():
    from spendguard.manage.admission.spend_refusal_error import MeteredCallRefused

    calls, retry_waits, poll_waits, admissions = [], [], [], []
    held = [True]
    class QueueRow(int):
        worker = "fixture-worker"
        lease_until = "fixture-lease"
    row = QueueRow(1)
    hold_free_recovery = lane_queue.hold_free_recovery
    def hold_with_recorded_poll_wait(*args, wait_for_poll, **kwargs):
        return hold_free_recovery(*args, **kwargs, wait_for_poll=lambda delay, end, _sleep: wait_for_poll(
            delay, end, lambda _delay: poll_waits.append(held[0])))
    def run_lane(*args, **kwargs):
        sleep_on_unrelated_thread()
        calls.append(len(calls) + 1)
        if len(calls) in (1, 4, 5):
            return execution_accessors.admit_prepared_provider_call(
                lambda: {"error": "server failure", "status_code": 500} if len(calls) == 4
                else ({"text": "unexpected retry"} if len(calls) == 5
                      else {"error": "limited", "status_code": 429, "retry_after_s": 0.01}))
        return {"error": "limited", "status_code": 429, "retry_after_s": 0.01}
    def suspend():
        held[0] = False
        return "slot"
    def reacquire(token, remaining):
        assert token == "slot" and remaining > 0
        held[0] = True
        return True
    lane = SimpleNamespace(TIMEOUT_S=30, run_prompt=run_lane)
    fan = execution_accessors.bulk_fan_admission_context.set((None, lambda: not admissions.append(True)))
    try:
        with (patch.object(adapters, "_lane_for", return_value=("fixture-lane", lane)),
              patch.dict(os.environ, {"SPENDGUARD_LANE_QUEUE_DEADLINE_S": "2"}),
              patch.object(adapters, "_adapter_provider_already_admitted", return_value=False),
              patch.object(adapters.config, "api_key", return_value=None),
              patch.object(adapters, "_authoritative_lane_auth_status", return_value={"authed": True}),
              patch.object(dispatch, "holding", return_value=True),
              patch.object(dispatch, "suspend_current_admission", side_effect=suspend),
              patch.object(dispatch, "reacquire_suspended_admission", side_effect=reacquire),
              patch.object(dispatch, "shrink_connection_window"),
              patch.object(adapters, "_lane_cool"),
              patch.object(call_corpus_accessors, "resolve_calls_record_call"),
              patch.object(lane_balance, "quality_equivalent_free_substitutes", return_value=[]),
              patch.object(lane_queue, "record_open", return_value=row),
              patch.object(lane_queue, "record_close"),
              patch.object(lane_queue, "admit_queue_owned_row", return_value=True),
              patch.object(lane_queue, "row_results", return_value={row: {"state": "failed"}}),
              patch.object(lane_queue, "hold_free_recovery", side_effect=hold_with_recorded_poll_wait),
              patch.object(adapters, "time", adapter_clock_with_recorded_retry_wait(
                  lambda _delay: retry_waits.append(held[0])))):
            with pytest.raises(MeteredCallRefused):
                adapters._call_once("zai:glm-5.2", "fixture", max_tokens=300, timeout_s=30)
    finally:
        execution_accessors.bulk_fan_admission_context.reset(fan)
    assert calls == [1, 2, 3, 4]
    assert len(admissions) == 2
    assert retry_waits and poll_waits and not any(retry_waits + poll_waits)


def test_direct_zai_retries_only_after_releasing_and_reacquiring():
    events = []
    admissions = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"content": [{"type": "text", "text": "ok"}]}).encode()

    def send(*args, **kwargs):
        events.append("send")
        if events.count("send") == 1:
            raise urllib.error.HTTPError("fixture", 429, "limited", {"Retry-After": "0"},
                                         io.BytesIO(b'{"error":{"code":1302}}'))
        return Response()

    fan = execution_accessors.bulk_fan_admission_context.set((None, lambda: not admissions.append("admit")))
    try:
        with (patch.object(zai_exec, "_key", return_value="fixture"),
              patch.object(zai_exec, "_open_zai_url", side_effect=send),
              patch.object(dispatch, "suspend_current_admission", wraps=dispatch.suspend_current_admission) as suspend,
              patch.object(dispatch, "reacquire_suspended_admission", wraps=dispatch.reacquire_suspended_admission) as reacquire):
            result = zai_exec.run_prompt("fixture", max_tokens=1)
    finally:
        execution_accessors.bulk_fan_admission_context.reset(fan)
    assert result["text"] == "ok" and events == ["send", "send"]
    assert admissions == ["admit"]
    assert suspend.call_count == reacquire.call_count == 1
    assert not dispatch.holding()


def test_direct_zai_partial_429_does_not_retry_thinking_request():
    body = {"error": {"code": 1302}, "usage": {"output_tokens": 1}, "content": [{"text": "partial"}]}
    def send(*args, **kwargs):
        raise urllib.error.HTTPError("fixture", 429, "limited", {}, io.BytesIO(json.dumps(body).encode()))

    from spendguard import models
    with (patch.object(zai_exec, "_key", return_value="fixture"),
          patch.object(models, "thinking_budget", return_value=1),
          patch.object(execution_accessors, "admit_prepared_provider_call", side_effect=send) as provider):
        result = zai_exec.run_prompt("fixture", max_tokens=2, reasoning="high")
    assert provider.call_count == 1 and result["usage"] == body["usage"] and result["partial_body"]


if __name__ == "__main__":
    test_rate_limit_rejection_excludes_provider_work()
    test_rate_limit_retry_delay_uses_header_or_jittered_backoff()
    test_zai_error_envelope_preserves_work_evidence()
    test_admitted_rejection_releases_and_reacquires_before_retry()
    test_admitted_rejection_that_cannot_fit_refuses_without_retry()
    test_admitted_partial_429_never_retries()
    test_rejection_without_dispatch_admission_refuses_retry()
    test_substitute_timeout_accounts_for_rate_limit_retry()
    test_queue_poll_rejection_does_not_authorize_later_server_failure()
    test_direct_zai_retries_only_after_releasing_and_reacquiring()
    test_direct_zai_partial_429_does_not_retry_thinking_request()
    print("PASS")
