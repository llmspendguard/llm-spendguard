"""A rejected batch row remains recoverable and informs later routing."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-batch-successor-collect-")

import json
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.generate import execution
from spendguard.generate.execution import submit, vendor_call
from spendguard.store.call_corpus import callio
from spendguard.store import reference_data

REQUESTED = "test-retired-model"
SUCCESSOR = "test-successor-model"
TASK = "test-task"
NOTICE = {"requested_model": REQUESTED, "model_used": SUCCESSOR, "reason": "model_not_found"}
REQUEST = {"custom_id": TASK, "method": "POST", "url": "/v1/chat/completions",
           "body": {"model": REQUESTED, "messages": [{"role": "user", "content": "hello\u2028world"}]}}


def test_collect_model_not_found_has_recoverable_successor():
    error = {"custom_id": TASK, "error": {"code": "model_not_found", "message": "unavailable"}}

    class Stream:
        def __init__(self, row):
            self.row = row

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self):
            return iter([(json.dumps(self.row, ensure_ascii=False) + "\n").encode()])

        def iter_lines(self):
            return iter(json.dumps(self.row, ensure_ascii=False).splitlines())

    client = SimpleNamespace(
        batches=SimpleNamespace(retrieve=lambda _: SimpleNamespace(
            output_file_id=None, error_file_id="error", input_file_id="input")),
        files=SimpleNamespace(with_streaming_response=SimpleNamespace(
            content=lambda file_id: Stream(REQUEST if file_id == "input" else error))))
    with patch.object(execution, "resolve_unserved_model", return_value=(SUCCESSOR, NOTICE), create=True):
        rows = list(callio.guarded_collect("batch", "intent", REQUESTED, client=client))
    assert REQUESTED in reference_data.resolve_lane_unserved_ids(execution.BATCH_UNSERVED_LANE)
    assert rows[0][2]["substitution_notice"] == NOTICE
    assert rows[0][2]["resubmit_payload"] == {**REQUEST, "body": {**REQUEST["body"], "model": SUCCESSOR}}
    with patch.object(vendor_call, "known_unserved_reason", return_value=None), \
         patch.object(vendor_call, "resolve_unserved_model", return_value=(SUCCESSOR, NOTICE)), \
         patch.object(vendor_call, "warn_successor_substitution"), \
         patch("spendguard.generate.execution.execution_accessors.resolve_provider_for", return_value="openai"), \
         patch.object(submit, "build_chat_batch_jsonl", return_value=("unused", 1)) as builder, \
         patch.object(submit, "guarded_submit", return_value="batch"):
        submission = submit.submit_chat_tasks(["prompt"], REQUESTED, cap_dollars=1)
    assert builder.call_args.args[1] == SUCCESSOR
    assert submission["substitution_notice"] == NOTICE


def test_settled_batch_surfaces_row_recovery():
    payload = {**REQUEST, "body": {**REQUEST["body"], "model": SUCCESSOR}}
    detail = {"error": "unavailable", "provider_error": {"code": "model_not_found"},
              "substitution_notice": NOTICE, "resubmit_payload": payload}
    with patch.object(callio, "batch_status", return_value={"batch": {"output_ready": True}}), \
         patch.object(callio, "guarded_collect", return_value=iter([(TASK, None, detail)])):
        result = callio.collect_chat_tasks(["batch"], "intent", REQUESTED)
    assert result["substitutions"][TASK] == {"substitution_notice": NOTICE, "resubmit_payload": payload}


def test_unrecoverable_input_does_not_guess_the_rejected_model():
    error = {"custom_id": TASK, "error": {"code": "model_not_found", "message": "unavailable"}}

    class ErrorStream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self):
            return ((line + "\n").encode() for line in self.iter_lines())

        def iter_lines(self):
            return iter([json.dumps(error)])

    client = SimpleNamespace(
        batches=SimpleNamespace(retrieve=lambda _: SimpleNamespace(
            output_file_id=None, error_file_id="error", input_file_id=None)),
        files=SimpleNamespace(with_streaming_response=SimpleNamespace(content=lambda _: ErrorStream())))
    with patch.object(reference_data, "resolve_merge_lane_observation") as mark, \
         patch.object(execution, "resolve_unserved_model", return_value=(SUCCESSOR, NOTICE)):
        rows = list(callio.guarded_collect("batch", "intent", REQUESTED, client=client))
    mark.assert_not_called()
    assert rows[0][2]["recovery_gap"]


def test_settled_batch_surfaces_unrecoverable_input_gap():
    gap = "batch input row unavailable"
    detail = {"error": "unavailable", "recovery_gap": gap}
    with patch.object(callio, "batch_status", return_value={"batch": {"output_ready": True}}), \
         patch.object(callio, "guarded_collect", return_value=iter([(TASK, None, detail)])):
        result = callio.collect_chat_tasks(["batch"], "intent", REQUESTED)
    assert result["recovery_gaps"][TASK] == gap


def test_recovery_downloads_the_input_only_once_per_batch():
    requests = [REQUEST, {**REQUEST, "custom_id": TASK + "-second"}]
    errors = [{"custom_id": row["custom_id"], "error": {"code": "model_not_found", "message": "unavailable"}}
              for row in requests]
    downloads = []

    class BatchRecoveryStream:
        def __init__(self, rows):
            self.rows = rows

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self):
            return ((line + "\n").encode() for line in self.iter_lines())

        def iter_lines(self):
            return (json.dumps(row) for row in self.rows)

    def open_batch_recovery_stream(file_id):
        downloads.append(file_id)
        return BatchRecoveryStream(requests if file_id == "input" else errors)

    client = SimpleNamespace(
        batches=SimpleNamespace(retrieve=lambda _: SimpleNamespace(
            output_file_id=None, error_file_id="error", input_file_id="input")),
        files=SimpleNamespace(with_streaming_response=SimpleNamespace(content=open_batch_recovery_stream)))
    with patch.object(execution, "resolve_unserved_model", return_value=(SUCCESSOR, NOTICE)):
        rows = list(callio.guarded_collect("batch", "intent", REQUESTED, client=client))
    assert downloads.count("input") == 1
    assert len(rows) == len(requests)
    assert all(row[2]["resubmit_payload"]["body"]["model"] == SUCCESSOR for row in rows)



def test_recovery_preserves_other_unserved_models_with_stale_reads():
    other_model = REQUESTED + "-other"
    requests = [REQUEST, {**REQUEST, "custom_id": TASK + "-other",
                          "body": {**REQUEST["body"], "model": other_model}}]
    errors = [{"custom_id": row["custom_id"], "error": {"code": "model_not_found", "message": "unavailable"}}
              for row in requests]

    class StaleReadRecoveryStream:
        def __init__(self, rows):
            self.rows = rows

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self):
            return ((line + "\n").encode() for line in self.iter_lines())

        def iter_lines(self):
            return (json.dumps(row) for row in self.rows)

    client = SimpleNamespace(
        batches=SimpleNamespace(retrieve=lambda _: SimpleNamespace(
            output_file_id=None, error_file_id="error", input_file_id="input")),
        files=SimpleNamespace(with_streaming_response=SimpleNamespace(
            content=lambda file_id: StaleReadRecoveryStream(requests if file_id == "input" else errors))))
    with patch.object(reference_data, "resolve_lane_unserved_ids", return_value=[]), \
         patch.object(execution, "resolve_unserved_model", return_value=(SUCCESSOR, NOTICE)):
        list(callio.guarded_collect("batch", "intent", REQUESTED, client=client))
    assert {REQUESTED, other_model} <= set(reference_data.resolve_lane_unserved_ids(execution.BATCH_UNSERVED_LANE))


if __name__ == "__main__":
    test_collect_model_not_found_has_recoverable_successor()
    test_settled_batch_surfaces_row_recovery()
    test_unrecoverable_input_does_not_guess_the_rejected_model()
    test_settled_batch_surfaces_unrecoverable_input_gap()
    test_recovery_downloads_the_input_only_once_per_batch()
    test_recovery_preserves_other_unserved_models_with_stale_reads()
