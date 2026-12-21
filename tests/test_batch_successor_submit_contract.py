"""Offline regression for successor-aware asynchronous chat submission."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-batch-successor-submit-")

from unittest.mock import patch

from spendguard.generate.execution import submit, vendor_call

REQUESTED_MODEL = "gpt-5-nano"
SUCCESSOR_MODEL = "gpt-6-luna"
TEST_CAP = 1.0
NOTICE = {"requested_model": REQUESTED_MODEL, "model_used": SUCCESSOR_MODEL,
          "reason": "retired", "basis": "catalog:test", "price_delta_per_mtok": {}}


def test_chat_batch_resolves_successor_before_build_and_admission():
    observed = {}

    def build(tasks_path, model, **kwargs):
        observed["build_model"] = model
        return tasks_path, 1

    def admit(path, model, cap_dollars, **kwargs):
        observed["admitted_model"] = model
        observed["cap"] = cap_dollars
        return "test-batch"

    with patch.object(vendor_call, "known_unserved_reason", return_value="retired"), \
         patch.object(vendor_call, "resolve_unserved_model", return_value=(SUCCESSOR_MODEL, NOTICE)), \
         patch.object(vendor_call, "warn_successor_substitution"), \
         patch.object(submit, "build_chat_batch_jsonl", side_effect=build), \
         patch.object(submit, "guarded_submit", side_effect=admit):
        result = submit.submit_chat_tasks(["test prompt"], REQUESTED_MODEL, cap_dollars=TEST_CAP)
    assert observed == {"build_model": SUCCESSOR_MODEL, "admitted_model": SUCCESSOR_MODEL, "cap": TEST_CAP}
    assert result["substitution_notice"] == NOTICE


def test_prebuilt_batch_resolves_each_model_before_estimation():
    import json
    import os
    import tempfile
    from spendguard.store.call_corpus import call_corpus_accessors

    rows = [{"custom_id": "retired", "body": {"model": REQUESTED_MODEL}},
            {"custom_id": "live", "body": {"model": SUCCESSOR_MODEL}}]
    captured = {}
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "requests.jsonl")
        with open(path, "w") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")

        def capture_prebuilt_estimate(path, model, **kwargs):
            with open(path) as stream:
                captured["rows"] = [json.loads(line) for line in stream]
            captured["snapshot"] = call_corpus_accessors.resolve_calls_current().get("routing_snapshot")
            return {"requests": len(rows), "mode": "batch", "in_tok": 0, "out_tok": 0,
                    "out_basis": "declared", "token_basis": "test", "cost": TEST_CAP + 1,
                    "model": SUCCESSOR_MODEL}

        with patch.object(vendor_call, "known_unserved_reason", side_effect=lambda provider, model:
                          "retired" if model == REQUESTED_MODEL else None), \
             patch.object(vendor_call, "resolve_unserved_model", return_value=(SUCCESSOR_MODEL, NOTICE)), \
             patch.object(vendor_call, "warn_successor_substitution"), \
             patch.object(submit, "estimate_submission_jsonl_cost", side_effect=capture_prebuilt_estimate):
            try:
                submit.guarded_submit(path, REQUESTED_MODEL, TEST_CAP, submit=False)
            except RuntimeError as exc:
                assert "cap" in str(exc)
            else:
                raise AssertionError("successor estimate must be checked against caller cap")
        assert captured["rows"][0]["body"]["model"] == SUCCESSOR_MODEL
        assert captured["rows"][1] == rows[1]
        assert captured["snapshot"]["substitution_notice"] == NOTICE
        with open(path) as stream:
            assert [json.loads(line) for line in stream] == rows


def test_successor_estimation_failure_is_recorded_and_refused():
    import json
    import os
    import tempfile
    from spendguard.manage.admission import admission_accessors

    cause = "successor pricing unavailable"
    seen = []

    def fail_successor_estimate(path, model, **kwargs):
        with open(path) as stream:
            assert json.loads(stream.readline())["body"]["model"] == SUCCESSOR_MODEL
        assert model == SUCCESSOR_MODEL
        raise ValueError(cause)

    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "requests.jsonl")
        with open(path, "w") as stream:
            stream.write(json.dumps({"body": {"model": REQUESTED_MODEL}}) + "\n")
        with patch.object(vendor_call, "known_unserved_reason", return_value="retired"), \
             patch.object(vendor_call, "resolve_unserved_model", return_value=(SUCCESSOR_MODEL, NOTICE)), \
             patch.object(vendor_call, "warn_successor_substitution"), \
             patch.object(submit, "estimate_submission_jsonl_cost", side_effect=fail_successor_estimate), \
             patch.object(admission_accessors, "resolve__log", side_effect=seen.append):
            try:
                submit.guarded_submit(path, REQUESTED_MODEL, TEST_CAP, submit=False)
            except ValueError as error:
                assert cause in str(error)
            else:
                raise AssertionError("failed successor estimate must refuse")
    assert seen[-1]["decision"] == "estimate_unavailable_refused"
    assert cause in seen[-1]["cause"]


def test_unresolved_retired_model_never_reaches_batch_builder():
    with patch.object(vendor_call, "known_unserved_reason", return_value="retired"), \
         patch.object(vendor_call, "resolve_unserved_model", return_value=(REQUESTED_MODEL, None)), \
         patch.object(submit, "build_chat_batch_jsonl") as builder:
        try:
            submit.submit_chat_tasks(["prompt"], REQUESTED_MODEL, cap_dollars=TEST_CAP)
        except RuntimeError as exc:
            assert REQUESTED_MODEL in str(exc)
        else:
            raise AssertionError("an unserved model with no successor must be refused")
        builder.assert_not_called()


def test_unused_default_model_does_not_refuse_explicit_rows():
    import json
    import os
    import tempfile

    estimate = {"requests": 1, "mode": "batch", "in_tok": 1, "out_tok": 1,
                "out_basis": "declared", "token_basis": "test", "cost": 0}
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "requests.jsonl")
        with open(path, "w") as stream:
            stream.write(json.dumps({"custom_id": "task", "body": {"model": SUCCESSOR_MODEL}}) + "\n")
        with patch.object(vendor_call, "known_unserved_reason", side_effect=lambda provider, model:
                          "retired" if model == REQUESTED_MODEL else None), \
             patch.object(vendor_call, "resolve_unserved_model", return_value=(REQUESTED_MODEL, None)), \
             patch.object(submit, "estimate_submission_jsonl_cost", return_value=estimate), \
             patch("spendguard.platform.publish_indexed_submission_audit"):
            submit.guarded_submit(path, REQUESTED_MODEL, TEST_CAP, submit=False)


def test_batch_upload_receives_substitution_notice():
    import json
    import os
    import tempfile
    from types import SimpleNamespace
    from spendguard.store.call_corpus import call_corpus_accessors

    captured = {}
    estimate = {"requests": 1, "mode": "batch", "in_tok": 1, "out_tok": 1,
                "out_basis": "declared", "token_basis": "test", "cost": TEST_CAP / 2,
                "model": SUCCESSOR_MODEL}

    def capture_batch_upload(file, **kwargs):
        captured["row"] = json.loads(file.readline())
        captured["snapshot"] = call_corpus_accessors.resolve_calls_current().get("routing_snapshot")
        return SimpleNamespace(id="file")

    fake_client = SimpleNamespace(files=SimpleNamespace(create=capture_batch_upload),
                                  batches=SimpleNamespace(create=lambda **kwargs: SimpleNamespace(id="batch")))
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "requests.jsonl")
        with open(path, "w") as stream:
            stream.write(json.dumps({"custom_id": "task", "body": {"model": REQUESTED_MODEL}}) + "\n")
        with patch.object(vendor_call, "known_unserved_reason", side_effect=lambda provider, model:
                          "retired" if model == REQUESTED_MODEL else None), \
             patch.object(vendor_call, "resolve_unserved_model", return_value=(SUCCESSOR_MODEL, NOTICE)), \
             patch.object(vendor_call, "warn_successor_substitution"), \
             patch.object(submit, "estimate_submission_jsonl_cost", return_value=estimate), \
             patch.object(submit.bulk_resilience, "require_resilient"), \
             patch("openai.OpenAI", return_value=fake_client), \
             patch.object(submit, "_api_key", return_value=None):
            result = submit.guarded_submit(path, REQUESTED_MODEL, TEST_CAP, intent="test", preflight=False)
    assert result.substitution_notice == NOTICE
    assert captured["row"]["body"]["model"] == SUCCESSOR_MODEL
    assert captured["snapshot"]["substitution_notice"] == NOTICE


def test_successor_actual_price_is_checked_against_cap():
    import json
    import os
    import tempfile

    row = {"custom_id": "task", "body": {"model": REQUESTED_MODEL,
           "messages": [{"role": "user", "content": "price this request"}]}}
    expected_output_tokens = 1000
    with tempfile.TemporaryDirectory() as directory:
        requested_path = os.path.join(directory, "requested.jsonl")
        successor_path = os.path.join(directory, "successor.jsonl")
        with open(requested_path, "w") as stream:
            stream.write(json.dumps(row) + "\n")
        row["body"]["model"] = SUCCESSOR_MODEL
        with open(successor_path, "w") as stream:
            stream.write(json.dumps(row) + "\n")
        requested_cost = submit.estimate_submission_jsonl_cost(
            requested_path, REQUESTED_MODEL, avg_out_tokens=expected_output_tokens)["cost"]
        successor_cost = submit.estimate_submission_jsonl_cost(
            successor_path, SUCCESSOR_MODEL, avg_out_tokens=expected_output_tokens)["cost"]
        assert successor_cost > requested_cost
        cap = (requested_cost + successor_cost) / 2
        with patch.object(vendor_call, "known_unserved_reason", side_effect=lambda provider, model:
                          "retired" if model == REQUESTED_MODEL else None), \
             patch.object(vendor_call, "resolve_unserved_model", return_value=(SUCCESSOR_MODEL, NOTICE)), \
             patch.object(vendor_call, "warn_successor_substitution"):
            try:
                submit.guarded_submit(requested_path, REQUESTED_MODEL, cap, submit=False,
                                      avg_out_tokens=expected_output_tokens)
            except RuntimeError as exc:
                assert "cap" in str(exc)
            else:
                raise AssertionError("the successor price must exceed the caller cap")


def test_submission_audit_identifies_original_input_and_substitution():
    import json
    import os
    import tempfile

    estimate = {"requests": 1, "mode": "batch", "in_tok": 1, "out_tok": 1,
                "out_basis": "declared", "token_basis": "test", "cost": 0}
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "requests.jsonl")
        with open(path, "w") as stream:
            stream.write(json.dumps({"custom_id": "task", "body": {"model": REQUESTED_MODEL}}) + "\n")
        with patch.object(vendor_call, "known_unserved_reason", side_effect=lambda provider, model:
                          "retired" if model == REQUESTED_MODEL else None), \
             patch.object(vendor_call, "resolve_unserved_model", return_value=(SUCCESSOR_MODEL, NOTICE)), \
             patch.object(vendor_call, "warn_successor_substitution"), \
             patch.object(submit, "estimate_submission_jsonl_cost", return_value=estimate), \
             patch("spendguard.platform.publish_indexed_submission_audit") as audit:
            submit.guarded_submit(path, REQUESTED_MODEL, TEST_CAP, submit=False)
        record = audit.call_args.args[1]
        assert record["jsonl"] == path
        assert record["substitution_notices"] == [NOTICE]



def test_unlabelled_batch_booking_keeps_substitution_metadata():
    from unittest.mock import sentinel
    from spendguard.manage.admission import gate
    from spendguard.store.call_corpus import call_corpus_accessors

    previous = dict(call_corpus_accessors.resolve_calls_current())
    call_corpus_accessors._local.ctx = {"routing_snapshot": {"substitution_notice": NOTICE}}
    try:
        with patch.object(gate, "_budget_record", return_value=sentinel.booking_id), \
             patch.object(call_corpus_accessors, "resolve_calls_call_recording_consent_enabled", return_value=False), \
             patch.object(call_corpus_accessors, "resolve_calls_record_call", return_value="call") as record:
            booking_id = gate.record_accepted_batch_estimate({"cost": TEST_CAP, "model": SUCCESSOR_MODEL, "provider": "openai"})
        record.assert_called_once()
        assert booking_id is sentinel.booking_id
        assert call_corpus_accessors.resolve_calls_current()["routing_snapshot"]["substitution_notice"] == NOTICE
    finally:
        call_corpus_accessors._local.ctx = previous


def test_unlabelled_batch_booking_persists_notice_in_call_ledger():
    import json
    from spendguard import calls
    from spendguard.manage.admission import gate
    from spendguard.store.call_corpus import call_corpus_accessors

    previous = dict(call_corpus_accessors.resolve_calls_current())
    call_corpus_accessors._local.ctx = {"routing_snapshot": {"substitution_notice": NOTICE}}
    try:
        database = calls._calls_db()
        last_row = database.execute("SELECT COALESCE(MAX(rowid), 0) FROM calls").fetchone()[0]
        with patch.object(gate, "_budget_record"), \
             patch.object(call_corpus_accessors, "resolve_calls_call_recording_consent_enabled", return_value=False):
            gate.record_accepted_batch_estimate({"cost": TEST_CAP, "model": SUCCESSOR_MODEL, "provider": "openai"})
        row = database.execute("SELECT routing_snapshot_json FROM calls WHERE rowid > ? ORDER BY rowid DESC LIMIT 1",
                               (last_row,)).fetchone()
        assert row is not None
        assert json.loads(row[0])["substitution_notice"] == NOTICE
    finally:
        call_corpus_accessors._local.ctx = previous


if __name__ == "__main__":
    test_chat_batch_resolves_successor_before_build_and_admission()
    test_prebuilt_batch_resolves_each_model_before_estimation()
    test_successor_estimation_failure_is_recorded_and_refused()
    test_unresolved_retired_model_never_reaches_batch_builder()
    test_unused_default_model_does_not_refuse_explicit_rows()
    test_batch_upload_receives_substitution_notice()
    test_successor_actual_price_is_checked_against_cap()
    test_submission_audit_identifies_original_input_and_substitution()
    test_unlabelled_batch_booking_keeps_substitution_metadata()
    test_unlabelled_batch_booking_persists_notice_in_call_ledger()
