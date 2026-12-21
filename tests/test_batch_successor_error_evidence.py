"""Batch collection retains structured model failure evidence for successor routing."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-batch-successor-evidence-")

import json
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.generate import execution
from spendguard.store.call_corpus import callio

BATCH_ID = "test-batch"
TASK_ID = "test-task"
ERROR_CODE = "model_not_found"
ERROR_MESSAGE = "model unavailable"


def test_batch_collection_preserves_structured_error():
    row = {"custom_id": TASK_ID, "response": {"body": {"error": {
        "code": ERROR_CODE, "message": ERROR_MESSAGE}}}}

    class BatchStream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self):
            return ((line + "\n").encode() for line in self.iter_lines())

        def iter_lines(self):
            return iter([json.dumps(row)])

    client = SimpleNamespace(
        batches=SimpleNamespace(retrieve=lambda _: SimpleNamespace(output_file_id=BATCH_ID)),
        files=SimpleNamespace(with_streaming_response=SimpleNamespace(
            content=lambda _: BatchStream())))
    with patch.object(execution, "resolve_unserved_model", return_value=("test-model", None)):
        result = list(callio.guarded_collect([BATCH_ID], "test-intent", "test-model", client=client))
    assert result[0][:2] == (TASK_ID, None)
    assert result[0][2]["error"] == ERROR_MESSAGE
    assert result[0][2]["provider_error"] == row["response"]["body"]["error"]
    assert result[0][2]["recovery_gap"]


def test_batch_tasks_preserve_failure_details():
    detail = {"code": ERROR_CODE, "message": ERROR_MESSAGE}
    batch_ids = [BATCH_ID, BATCH_ID + "-second"]
    with patch.object(callio, "batch_status", return_value={bid: {"output_ready": True} for bid in batch_ids}), \
         patch.object(callio, "guarded_collect", return_value=iter([
             (TASK_ID, None, {"error": ERROR_MESSAGE, "provider_error": detail})])):
        result = callio.collect_chat_tasks(batch_ids, "test-intent", "test-model")
    assert result["failed"][TASK_ID] == ERROR_MESSAGE
    assert result["failed_details"][TASK_ID] == detail


def test_batch_collection_reads_error_file_without_output():
    error_row = {"custom_id": TASK_ID, "error": {"code": ERROR_CODE, "message": ERROR_MESSAGE}}

    class ErrorStream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self):
            return ((line + "\n").encode() for line in self.iter_lines())

        def iter_lines(self):
            return iter([json.dumps(error_row)])

    client = SimpleNamespace(
        batches=SimpleNamespace(retrieve=lambda _: SimpleNamespace(
            status="completed", output_file_id=None, error_file_id=BATCH_ID)),
        files=SimpleNamespace(with_streaming_response=SimpleNamespace(content=lambda _: ErrorStream())))
    assert callio.batch_status(BATCH_ID, client=client)[BATCH_ID]["output_ready"]
    with patch.object(execution, "resolve_unserved_model", return_value=("test-model", None)):
        rows = list(callio.guarded_collect(BATCH_ID, "test-intent", "test-model", client=client))
    assert rows[0][:2] == (TASK_ID, None)
    assert rows[0][2]["error"] == ERROR_MESSAGE
    assert rows[0][2]["provider_error"] == error_row["error"]
    assert rows[0][2]["recovery_gap"]


if __name__ == "__main__":
    test_batch_collection_preserves_structured_error()
    test_batch_tasks_preserve_failure_details()
    test_batch_collection_reads_error_file_without_output()
