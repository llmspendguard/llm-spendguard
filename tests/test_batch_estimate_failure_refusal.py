"""Batch cost failures must stop submission, with a recorded and overridable cause."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-batch-estimate-failure-")

import io
import os
import sqlite3
from unittest.mock import patch

from spendguard import gate as batch_gate
from spendguard.gate import SpendGateRefused

ESTIMATE_ERROR_MESSAGE = "estimator crashed"


def _batch_estimate_test_failure(*args, **kwargs):
    raise ValueError(ESTIMATE_ERROR_MESSAGE)


def _batch_recording_lock_failure(*args, **kwargs):
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    raise error


def _batch_estimate_test_input():
    return {"purpose": "batch", "file": io.BytesIO(b"{}\n")}


def _batch_test_refusal_records(records):
    return [record for record in records if "refus" in str(record).lower()]


def test_batch_estimator_failure_refuses_and_records():
    records = []
    with patch.object(batch_gate, "_estimate_openai_jsonl", _batch_estimate_test_failure), \
         patch.object(batch_gate, "_log", records.append):
        try:
            batch_gate._guard(batch_gate._gate_openai_files, _batch_estimate_test_input(), ())
        except SpendGateRefused as error:
            assert "ValueError" in str(error) and ESTIMATE_ERROR_MESSAGE in str(error)
            assert "estimate" in type(error).__name__.lower()
        else:
            raise AssertionError("failed estimate admitted the batch")
    assert _batch_test_refusal_records(records), records


def test_anthropic_batch_estimator_failure_refuses_and_records():
    records = []
    with patch.object(batch_gate, "_estimate_anthropic_requests", _batch_estimate_test_failure), \
         patch.object(batch_gate, "_log", records.append):
        try:
            batch_gate._guard(batch_gate._gate_anthropic, {"requests": [{}]}, ())
        except SpendGateRefused as error:
            assert "ValueError" in str(error) and ESTIMATE_ERROR_MESSAGE in str(error)
            assert "estimate" in type(error).__name__.lower()
        else:
            raise AssertionError("failed Anthropic estimate admitted the batch")
    assert _batch_test_refusal_records(records), records


def test_anthropic_batch_missing_params_refuses_and_records():
    records = []
    with patch.object(batch_gate, "_log", records.append):
        try:
            batch_gate._guard(batch_gate._gate_anthropic, {"requests": [{}]}, ())
        except SpendGateRefused as error:
            assert "params" in str(error)
        else:
            raise AssertionError("a request without params was admitted with a zero estimate")
    assert _batch_test_refusal_records(records), records


def test_batch_estimator_failure_env_force_records_override():
    records = []
    with patch.dict(os.environ, {"GATE_FORCE": "1"}), \
         patch.object(batch_gate, "_estimate_openai_jsonl", _batch_estimate_test_failure), \
         patch.object(batch_gate, "_log", records.append):
        batch_gate._guard(batch_gate._gate_openai_files, _batch_estimate_test_input(), ())
    assert any("forc" in str(record).lower() or "override" in str(record).lower() for record in records), records


def test_batch_estimator_failure_force_records_override():
    records = []
    with patch.object(batch_gate, "_estimate_openai_jsonl", _batch_estimate_test_failure), \
         patch.object(batch_gate, "_log", records.append):
        batch_gate._guard(batch_gate._gate_openai_files, _batch_estimate_test_input(), (), force=True)
    assert any("forc" in str(record).lower() or "override" in str(record).lower() for record in records), records


def test_batch_cap_check_failure_refuses_and_records():
    records = []
    estimate = {"cost": 0, "model": "test", "provider": "test"}
    with patch.object(batch_gate, "_estimate_openai_jsonl", return_value=estimate), \
         patch.object(batch_gate, "_meta_gate", return_value=False), \
         patch.object(batch_gate, "_batch1_check"), patch.object(batch_gate, "_bulkgate_check"), \
         patch.object(batch_gate, "_budget_check", _batch_estimate_test_failure), \
         patch.object(batch_gate, "_log", records.append):
        try:
            batch_gate._guard(batch_gate._gate_openai_files, _batch_estimate_test_input(), ())
        except SpendGateRefused as error:
            assert "ValueError" in str(error) and ESTIMATE_ERROR_MESSAGE in str(error)
        else:
            raise AssertionError("failed cap check admitted the batch")
    assert _batch_test_refusal_records(records), records


def test_batch_recording_sqlite_lock_still_allows():
    estimate = {"cost": 0, "model": "test", "provider": "test"}
    with patch.object(batch_gate, "_estimate_openai_jsonl", return_value=estimate), \
         patch.object(batch_gate, "_meta_gate", return_value=False), \
         patch.object(batch_gate, "_batch1_check"), patch.object(batch_gate, "_bulkgate_check"), \
         patch.object(batch_gate, "_budget_check"), patch.object(batch_gate, "_decide"), \
         patch.object(batch_gate, "_worst_case_check"), \
         patch.object(batch_gate, "record_accepted_batch_estimate", _batch_recording_lock_failure):
        batch_gate._guard(batch_gate._gate_openai_files, _batch_estimate_test_input(), ())


def test_registered_cost_estimate_is_opt_in():
    records = []
    with patch.object(batch_gate, "_log", records.append):
        with patch.object(batch_gate, "_EXTRA", []):
            batch_gate.register("provider", "Batch", "create", _batch_estimate_test_failure)
            registered = batch_gate._EXTRA[-1][3]
        batch_gate._guard(registered, {}, ())
        try:
            batch_gate._guard(registered, {}, (), cost_estimate=True)
        except SpendGateRefused as error:
            assert "ValueError" in str(error) and ESTIMATE_ERROR_MESSAGE in str(error)
        else:
            raise AssertionError("registered cost estimate failure was admitted")
    assert _batch_test_refusal_records(records), records


if __name__ == "__main__":
    failures = []
    for check in (test_batch_estimator_failure_refuses_and_records,
                  test_batch_estimator_failure_force_records_override,
                  test_batch_estimator_failure_env_force_records_override,
                  test_anthropic_batch_estimator_failure_refuses_and_records,
                  test_anthropic_batch_missing_params_refuses_and_records,
                  test_batch_recording_sqlite_lock_still_allows,
                  test_batch_cap_check_failure_refuses_and_records,
                  test_registered_cost_estimate_is_opt_in):
        try:
            check()
        except Exception as error:
            failures.append((check.__name__, repr(error)))
    if failures:
        raise AssertionError(failures)
