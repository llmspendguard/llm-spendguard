"""Structured rejection evidence permits retry only before provider work."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-rejection-evidence-")
from unittest.mock import patch
import io
import json
import urllib.error
from types import SimpleNamespace

import pytest

from spendguard.generate.execution import execution_accessors, zai_exec
from spendguard.manage.token_operations import lane_recovery
from spendguard.manage.admission.spend_refusal_error import LaneRetryableRefusal
from spendguard import adapters, dispatch
from spendguard.store.call_corpus import call_corpus_accessors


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
    def run_lane(*args, **kwargs):
        def send():
            calls.append("send")
            return ({"error": "limited", "status_code": 429, "error_code": "1302", "retry_after_s": 0.1}
                    if len(calls) == 1 else {"text": "served"})
        return execution_accessors.admit_prepared_provider_call(send)
    lane = SimpleNamespace(TIMEOUT_S=300, run_prompt=run_lane)
    def suspend():
        calls.append("release")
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
              patch.object(lane_recovery.time, "sleep", side_effect=lambda delay: calls.append("wait")),
              patch.object(call_corpus_accessors, "resolve_calls_record_call") as rows):
            result = adapters._call_once("zai:glm-5.2", "fixture", max_tokens=300, _no_sub=True, timeout_s=30)
    finally:
        execution_accessors.bulk_fan_admission_context.reset(fan)
    assert result["text"] == "served"
    assert calls == ["send", "release", "wait", "acquire", "send"]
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
              patch.object(zai_exec.urllib.request, "urlopen", side_effect=send),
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
    test_direct_zai_retries_only_after_releasing_and_reacquiring()
    test_direct_zai_partial_429_does_not_retry_thinking_request()
    print("PASS")
