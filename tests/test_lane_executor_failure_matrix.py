"""Exercise provider-shaped failures through both executor boundaries without network calls."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-lane-executor-matrix-")

import io
import json
import os
import errno
import socket
import urllib.error
from unittest.mock import patch

from spendguard.generate.execution import codex_exec, execution_accessors, zai_exec
from spendguard.manage.token_operations import lane_recovery, token_operations_accessors
from test_lane_failure_decision_grid import observe_lane_failure_cell


LONG_ERROR = "provider failure evidence " * 40
RETRY_SECONDS = 9
LARGE_PROMPT = "prompt content " * 10000


def test_codex_executor_structured_failure_matrix():
    samples = [
        ({"provider_error": {"status": 429}}, "rate_limited"),
        ({"provider_error": {"status": 429}, "retry_after_s": RETRY_SECONDS}, "rate_limited"),
        ({"provider_error": {"status": 413}}, "payload_too_large"),
        ({"provider_error": {"error": {"code": "model_not_found"}}}, "model_not_served"),
        ({"timed_out": True}, "deadline_expired"),
    ]
    for envelope, expected in samples:
        with patch.object(codex_exec, "_daemon_enabled", return_value=True), patch.object(
                token_operations_accessors, "resolve_run_warm", return_value={"error": LONG_ERROR, **envelope}):
            result = codex_exec._run_prompt_in_cwd(LARGE_PROMPT if expected == "payload_too_large" else "prompt")
        assert result["error"] == LONG_ERROR
        if "retry_after_s" in envelope:
            assert result.get("retry_after_s") == envelope["retry_after_s"]
        assert lane_recovery.classify_lane_failure(result) == expected


def test_zai_executor_http_failure_matrix():
    samples = [(429, None, "rate_limited"), (429, RETRY_SECONDS, "rate_limited"),
               (413, None, "payload_too_large")]
    for status, retry_after, expected in samples:
        headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}
        error = urllib.error.HTTPError(None, status, "failed", headers,
                                       io.BytesIO(LONG_ERROR.encode()))
        with patch.object(zai_exec, "_key", return_value=os.urandom(16).hex()), patch.object(
                zai_exec, "_ZAI_MAX_REFUSAL_RETRIES", 0), patch.object(
                execution_accessors, "admit_prepared_provider_call", side_effect=error):
            result = zai_exec.run_prompt(LARGE_PROMPT if expected == "payload_too_large" else "prompt", max_tokens=16)
        assert LONG_ERROR in result["error"]
        assert lane_recovery.classify_lane_failure(result) == expected
        assert result.get("retry_after_s") == retry_after


def test_zai_executor_model_not_served():
    payload = json.dumps({"error": {"code": "model_not_found", "message": LONG_ERROR}}).encode()
    error = urllib.error.HTTPError(None, 404, "failed", {}, io.BytesIO(payload))
    with patch.object(zai_exec, "_key", return_value=os.urandom(16).hex()), patch.object(
            execution_accessors, "admit_prepared_provider_call", side_effect=error):
        result = zai_exec.run_prompt("prompt", max_tokens=16)
    assert LONG_ERROR in result["error"]
    assert lane_recovery.classify_lane_failure(result) == "model_not_served"


def test_zai_executor_timeout_failure():
    with patch.object(zai_exec, "_key", return_value=os.urandom(16).hex()), patch.object(
            execution_accessors, "admit_prepared_provider_call", side_effect=TimeoutError("deadline")):
        result = zai_exec.run_prompt("prompt", max_tokens=16)
    assert lane_recovery.classify_lane_failure(result) == "deadline_expired"


def test_zai_executor_wrapped_connect_timeout_is_transient():
    class ConnectErrnoFailure(OSError):
        pass

    reasons = (TimeoutError("connect"), socket.timeout("connect"), ConnectErrnoFailure(errno.ETIMEDOUT, "connect"))
    for reason in reasons:
        with patch.object(zai_exec, "_key", return_value=os.urandom(16).hex()), patch.object(
                execution_accessors, "admit_prepared_provider_call", side_effect=urllib.error.URLError(reason)):
            result = zai_exec.run_prompt("prompt", max_tokens=16, adapter_managed_retry=True)
        assert lane_recovery.classify_lane_failure(result) == "transient", result


def test_executor_failures_record_confirmed_auth_and_deadline():
    for executor in ("codex", "zai"):
        for timeout in (False, True):
            def run_fake_executor(executor=executor, timeout=timeout):
                if executor == "codex":
                    envelope = {"error": LONG_ERROR, "timed_out": timeout}
                    with patch.object(codex_exec, "_daemon_enabled", return_value=True), patch.object(
                            token_operations_accessors, "resolve_run_warm", return_value=envelope):
                        return codex_exec._run_prompt_in_cwd("prompt")
                error = TimeoutError(LONG_ERROR) if timeout else urllib.error.HTTPError(
                    None, 401, "failed", {}, io.BytesIO(LONG_ERROR.encode()))
                with patch.object(zai_exec, "_key", return_value=os.urandom(16).hex()), patch.object(
                        execution_accessors, "admit_prepared_provider_call", side_effect=error):
                    return zai_exec.run_prompt("prompt", max_tokens=16, adapter_managed_retry=True)
            observed = observe_lane_failure_cell(refuse_billed=True, auth="no", executor_result=run_fake_executor,
                                                  queue_deadline="zero", retry_backoff="zero",
                                                  include_call_records=True)
            rows = [row for row in observed["call_records"] if row.get("outcome") == "lane_failure"]
            assert rows
            expected = "deadline_expired" if timeout else ("not_allowed" if executor == "zai" else "auth")
            assert rows[0]["disposition_reason"] == expected, (executor, timeout, rows[0]["disposition_reason"])
            evidence = json.loads(rows[0]["provider_error"])
            assert LONG_ERROR in evidence["result"]["error"]
            assert evidence["elapsed_s"] >= 0 and evidence["budget_s"] > 0
            if not timeout and executor == "codex":
                assert evidence["result"]["auth_status"]["authed"] is False
                assert evidence["result"]["auth_confirmed"] is True


if __name__ == "__main__":
    test_codex_executor_structured_failure_matrix()
    test_zai_executor_http_failure_matrix()
    test_zai_executor_model_not_served()
    test_zai_executor_timeout_failure()
    test_zai_executor_wrapped_connect_timeout_is_transient()
    test_executor_failures_record_confirmed_auth_and_deadline()
