"""Structured lane errors retain their distinct causes."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-failure-evidence-")
from unittest.mock import Mock

from _private_module_time import private_module_time

from spendguard.manage.token_operations import lane_recovery


def test_lane_failure_evidence_classes():
    samples = [
        ({"error": "provider", "status_code": 429}, "rate_limited"),
        ({"error": "provider", "status_code": 429, "retry_after_s": 9}, "rate_limited"),
        ({"error": "provider", "deadline_expired": True}, "deadline_expired"),
        ({"error": "provider", "auth_confirmed": True}, "auth"),
        ({"error": "provider", "error_code": "model_not_found"}, "model_not_served"),
        ({"error": "provider", "status_code": 413}, "payload_too_large"),
        ({"error": "provider", "transport_error": True}, "transient"),
        ({"error": "provider"}, "unknown"),
    ]
    for result, expected in samples:
        assert lane_recovery.classify_lane_failure(result) == expected


def test_lane_failure_whole_error_ledger():
    from spendguard import calls
    from spendguard.store.spend_search.ledger_read import read_ledger_sql
    from spendguard.store.spend_search.ledger_read_contracts import LedgerSQLReadRequest

    evidence = "full-error-evidence-" * 100
    call_id = calls.record_call("test-provider", "test-model", "subscription", 0.0,
                                executor="test-lane", intent="test-intent", outcome="lane_failure",
                                provider_error=evidence, disposition_reason="unknown")
    rows = read_ledger_sql(LedgerSQLReadRequest("SELECT provider_error FROM calls WHERE id=?", (call_id,)))
    assert list(rows)[0].values[0] == evidence


def test_lane_failures_do_not_reuse_root_call_id():
    from unittest.mock import patch
    from spendguard.store.call_corpus import calls

    root = "fixture-lane-root-id"
    with patch.object(calls, "current", return_value={"root_call": root, "attempt": 1}):
        first = calls.record_call("fixture", "fixture", "subscription", 0.0,
                                  intent="fixture", outcome="lane_failure")
        second = calls.record_call("fixture", "fixture", "subscription", 0.0,
                                   intent="fixture", outcome="lane_failure")
        success = calls.record_call("fixture", "fixture", "subscription", 0.0,
                                    intent="fixture", outcome="ok")
    assert len({first, second, success}) == 3
    assert success == root


def test_retryable_lane_refusal_preserves_retry_after():
    from unittest.mock import patch
    from spendguard.generate.execution import vendor_call
    from spendguard.manage.admission.spend_refusal_error import LaneUnavailableRefusal, MeteredCallRefused

    with patch("spendguard.analyze.measurement.record_decision"):
        for reason in ("rate_limited", "transient"):
            try:
                vendor_call._record_lane_metering_transition(
                    "codex", "miss:" + reason, "example", retry_after=9)
            except MeteredCallRefused as error:
                assert not isinstance(error, LaneUnavailableRefusal)
                assert error.retry_after == 9
                assert error.reason == "miss:" + reason
            else:
                raise AssertionError("retryable refusal was not raised")


def test_lane_retry_preserves_unstructured_retry_after_delay():
    from unittest.mock import patch

    delay = 3.0
    waits = []
    result = {"error": "fixture", "retry_after_s": delay}
    proof = lane_recovery.LaneRecoveryProof("fixture")
    with (patch.object(lane_recovery, "recovery_setting", side_effect=lambda key, default: 0 if key == "backoff_s" else default),
          patch.object(proof, "recovery_event")):
        lane_recovery.retry_free_lane(lambda: result, proof, wait_for_retry=lambda seconds, deadline: waits.append(seconds))
    assert waits == [delay] * (lane_recovery.LANE_RETRY_ATTEMPTS_DEFAULT - 1)


def test_lane_attempt_concurrency_tracks_overlapping_attempts():
    from spendguard.generate.execution import adapters
    with adapters._lane_attempt_inflight("test-lane") as first:
        assert first() == 1
        with adapters._lane_attempt_inflight("test-lane") as second:
            assert first() == second() == 2
    with adapters._lane_attempt_inflight("test-lane") as last:
        assert last() == 1


def test_zai_adapter_managed_attempt_returns_first_http_failure():
    import io
    import urllib.error
    from unittest.mock import patch
    from spendguard.generate.execution import execution_accessors, zai_exec

    def fail_request(*args, **kwargs):
        raise urllib.error.HTTPError("fixture", 429, "limited", {}, io.BytesIO(b"whole evidence"))

    with (patch.object(zai_exec, "_key", return_value="fixture"),
          patch.object(execution_accessors, "admit_prepared_provider_call", side_effect=fail_request) as send):
        result = zai_exec.run_prompt("fixture", model="fixture", max_tokens=1, adapter_managed_retry=True)
    assert send.call_count == 1
    assert result["status_code"] == 429
    assert "whole evidence" in result["error"]


def test_zai_direct_retry_records_refusal_before_next_attempt():
    import io
    import json
    import urllib.error
    from unittest.mock import patch
    from spendguard.generate.execution import execution_accessors, zai_exec
    from spendguard.store.spend_search.ledger_read import read_ledger_sql
    from spendguard.store.spend_search.ledger_read_contracts import LedgerSQLReadRequest

    evidence = "direct-zai-retry-whole-evidence-" * 30
    request = LedgerSQLReadRequest("SELECT provider_error FROM calls WHERE executor=? AND outcome=?",
                                   ("zai-coding", "refused"))

    class SuccessResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"content": [{"type": "text", "text": "ok"}]}).encode()

    def send(*args, **kwargs):
        if send.count == 0:
            send.count += 1
            body = json.dumps({"error": {"code": 1302, "message": evidence}}).encode()
            raise urllib.error.HTTPError("fixture", 429, "limited", {}, io.BytesIO(body))
        rows = read_ledger_sql(request)
        assert any(evidence in str(row.values[0]) for row in rows), (len(evidence), [(len(str(row.values[0])), str(row.values[0]).find(evidence)) for row in rows])
        return SuccessResponse()

    send.count = 0
    with (patch.object(zai_exec, "_key", return_value="fixture"),
          patch.object(zai_exec, "time", private_module_time(zai_exec, sleep=Mock())),
          patch.object(execution_accessors, "admit_prepared_provider_call", side_effect=send)):
        result = zai_exec.run_prompt("fixture", model="fixture", max_tokens=1)
    assert result.get("text") == "ok", result


def test_codex_broker_auth_retry_records_failure_before_next_worker():
    from unittest.mock import Mock
    from spendguard import calls
    from spendguard.manage.token_operations import codex_daemon
    from spendguard.store.spend_search.ledger_read import read_ledger_sql
    from spendguard.store.spend_search.ledger_read_contracts import LedgerSQLReadRequest
    from test_codex_daemon_worker_pool import _pool_guard_fake_child, _pool_guard_wait_recovery

    evidence = "complete codex auth protocol failure " * 30
    request = LedgerSQLReadRequest("SELECT provider_error FROM calls WHERE executor=? AND outcome=?",
                                   ("codex", "lane_failure"))
    calls.record_call("fixture", "fixture", "subscription", 0.0)
    workers = []

    def factory():
        worker = _pool_guard_fake_child()
        if not workers:
            worker.run_warm.return_value = {"error": evidence, "auth_error": True}
        else:
            def succeed(**kwargs):
                assert any(evidence in str(row.values[0]) for row in read_ledger_sql(request))
                return {"text": "ok", "error": None}
            worker.run_warm = Mock(side_effect=succeed)
        workers.append(worker)
        return worker

    pool = codex_daemon._CodexDaemonPool(factory, size=2)
    try:
        pool.ensure_running()
        assert pool.run_warm(prompt="fixture", model="fixture")["text"] == "ok"
    finally:
        _pool_guard_wait_recovery(pool)
        pool.shutdown()


def test_codex_reader_preserves_partial_output_and_pipe_error():
    from types import SimpleNamespace
    from unittest.mock import patch
    from spendguard.manage.token_operations import codex_daemon, warm_stdio_daemon

    daemon = codex_daemon._CodexDaemon()
    waiter = daemon._register_waiter(1)
    evidence = "unclosed complete evidence " * 30
    stream = SimpleNamespace(fileno=lambda: 42)
    process = SimpleNamespace(stdout=stream, poll=lambda: None)
    with (patch.object(warm_stdio_daemon.select, "select", return_value=([stream], [], [])),
          patch.object(warm_stdio_daemon.os, "read", side_effect=[evidence.encode(), OSError("pipe evidence")]),
          patch.object(daemon, "_capture_warm_transport_bytes")):
        daemon._reader_loop(process)
    assert waiter["msg"]["stdout_partial"] == evidence
    assert "pipe evidence" in waiter["msg"]["error"]


def test_zai_direct_retry_respects_caller_deadline():
    import io
    import urllib.error
    from unittest.mock import patch
    from spendguard.generate.execution import execution_accessors, zai_exec
    from spendguard.manage.admission.spend_refusal_error import LaneRetryableRefusal
    import pytest

    error = urllib.error.HTTPError("fixture", 429, "limited", {"Retry-After": "120"},
                                   io.BytesIO(b'{"error":{"code":1302}}'))
    retry_wait = Mock()
    with (patch.object(zai_exec, "_key", return_value="fixture"),
          patch.object(zai_exec, "time", private_module_time(zai_exec, sleep=retry_wait)),
          patch.object(execution_accessors, "admit_prepared_provider_call", side_effect=error)):
        with pytest.raises(LaneRetryableRefusal):
            zai_exec.run_prompt("fixture", model="fixture", max_tokens=1, timeout=2)
    retry_wait.assert_not_called()


def test_json_reask_records_first_shape_failure():
    import json
    from types import SimpleNamespace
    from unittest.mock import patch
    from spendguard import adapters, guard, resource_state
    from spendguard.store.call_corpus import call_corpus_accessors

    resource_state._reset()
    replies = iter(("not JSON with whole evidence", "{}"))
    lane = SimpleNamespace(TIMEOUT_S=300, run_prompt=lambda *a, **kw: {"text": next(replies)})
    settings = {"lane_json_reask": 1, "attempts": 1, "queue_deadline_s": 0.0, "backoff_s": 0.0}
    with (patch.object(adapters, "_lane_for", return_value=("json-test", lane)),
          patch.object(adapters.config, "api_key", return_value=None),
          patch.object(adapters, "_authoritative_lane_auth_status", return_value={"authed": True}),
          patch.object(lane_recovery, "recovery_setting", side_effect=lambda key, default: settings.get(key, default)),
          patch.object(guard, "record_decision"),
          patch.object(call_corpus_accessors, "resolve_calls_record_call") as record):
        result = adapters._call_once("zai:glm-5.2", "evidence", schema={"type": "object"},
                                     max_tokens=300, _no_sub=True, allow_metered_fallback=True)
    failures = [c.kwargs for c in record.call_args_list if c.kwargs.get("outcome") == "lane_failure"]
    assert result["text"] == "{}"
    assert len(failures) == 1
    assert json.loads(failures[0]["provider_error"])["result"]["text"] == "not JSON with whole evidence"


def test_kimi_warm_failure_preserves_complete_result():
    from types import SimpleNamespace
    from spendguard.generate.execution.subscription_cli_results import kimi_warm_prompt_result

    evidence = "whole warm error " * 100
    result = kimi_warm_prompt_result("prompt", "model", None, 1, None,
                                     lambda *a, **kw: {"error": "failed", "stderr": evidence},
                                     lambda *a, **kw: None,
                                     task_deadlines=SimpleNamespace(task_admitted_at=1))
    assert result["stderr"] == evidence


def test_kimi_intermediate_failure_written_before_success():
    import json
    from types import SimpleNamespace
    from unittest.mock import patch
    from spendguard import adapters, guard, resource_state
    from spendguard.generate.execution.subscription_cli_results import kimi_warm_prompt_result
    from spendguard.store.spend_search.ledger_read import read_ledger_sql
    from spendguard.store.spend_search.ledger_read_contracts import LedgerSQLReadRequest

    resource_state._reset()
    evidence = "complete intermediate error " * 100
    def run_lane(*args, failure_callback=None, **kwargs):
        warm = kimi_warm_prompt_result("prompt", "model", None, 1, None,
                                       lambda *a, **kw: {"error": "warm failed", "stderr": evidence},
                                       lambda *a, **kw: None, failure_callback=failure_callback)
        assert warm is None
        return {"text": "success"}
    lane = SimpleNamespace(TIMEOUT_S=300, LANE_SUPPORTS_FAILURE_CALLBACK=True, run_prompt=run_lane)
    with (patch.object(adapters, "_lane_for", return_value=("kimi-test", lane)),
          patch.object(adapters.config, "api_key", return_value=None),
          patch.object(adapters, "_authoritative_lane_auth_status", return_value={"authed": True}),
          patch.object(guard, "record_decision")):
        result = adapters._call_once("zai:glm-5.2", "evidence", max_tokens=300, _no_sub=True,
                                     allow_metered_fallback=True, intent="test-intermediate-kimi-failure")
    assert result["text"] == "success"
    rows = read_ledger_sql(LedgerSQLReadRequest(
        "SELECT provider_error FROM calls WHERE intent=? AND outcome=?",
        ("test-intermediate-kimi-failure", "lane_failure")))
    assert any(json.loads(row.values[0])["result"]["stderr"] == evidence for row in rows)


def test_cli_failed_envelopes_preserve_whole_output():
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import patch
    from spendguard import config
    from spendguard.generate.execution import subscription_cli_results, subscription_exec

    evidence = "full provider envelope " * 100
    completed = SimpleNamespace(returncode=0, stdout=evidence, stderr="complete stderr")
    agy = subscription_cli_results.antigravity_completed_response(
        completed, 0, lambda output: None, lambda result: (0, 0), lambda error: {"error": error})
    assert agy["stdout"] == evidence and agy["stderr"] == completed.stderr
    with (patch.object(subscription_exec, "_bin", return_value="fixture"),
          patch.object(config, "lane_exec_env", return_value={}),
          patch.object(subscription_exec, "run_owned_lane_subprocess", return_value=completed)):
        claude = subscription_exec.run_prompt("fixture")
    assert claude["stdout"] == evidence and claude["stderr"] == completed.stderr
    timeout = subprocess.TimeoutExpired("fixture", 1, output=evidence.encode(), stderr=b"partial stderr")
    with (patch.object(subscription_exec, "_bin", return_value="fixture"),
          patch.object(config, "lane_exec_env", return_value={}),
          patch.object(subscription_exec, "run_owned_lane_subprocess", side_effect=timeout)):
        timed_out = subscription_exec.run_prompt("fixture")
    assert timed_out["stdout"] == evidence and timed_out["stderr"] == "partial stderr"


def test_admitted_lane_failure_has_one_classified_row_per_attempt():
    from unittest.mock import patch
    from spendguard.generate.execution import adapters
    from test_lane_failure_decision_grid import observe_lane_failure_cell

    with patch.object(adapters, "_adapter_provider_already_admitted", return_value=True):
        observed = observe_lane_failure_cell(guarded_entry=True, caller_intent=True,
                                             no_metered_fallback=True, failure="timeout",
                                             include_call_records=True)
    failures = [row for row in observed["call_records"] if row.get("disposition") == "failed"]
    assert len(failures) == observed["dispatches"] == 1, failures
    assert failures[0]["outcome"] == "lane_failure"
    assert failures[0]["disposition_reason"] == "deadline_expired"


if __name__ == "__main__":
    test_lane_failure_evidence_classes()
    test_lane_failure_whole_error_ledger()
    test_lane_failures_do_not_reuse_root_call_id()
    test_retryable_lane_refusal_preserves_retry_after()
    test_lane_retry_preserves_unstructured_retry_after_delay()
    test_lane_attempt_concurrency_tracks_overlapping_attempts()
    test_zai_adapter_managed_attempt_returns_first_http_failure()
    test_zai_direct_retry_records_refusal_before_next_attempt()
    test_codex_broker_auth_retry_records_failure_before_next_worker()
    test_codex_reader_preserves_partial_output_and_pipe_error()
    test_zai_direct_retry_respects_caller_deadline()
    test_json_reask_records_first_shape_failure()
    test_kimi_warm_failure_preserves_complete_result()
    test_kimi_intermediate_failure_written_before_success()
    test_cli_failed_envelopes_preserve_whole_output()
    test_admitted_lane_failure_has_one_classified_row_per_attempt()
