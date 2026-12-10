"""Offline contract for streaming embedding Batch API results; run this file directly."""
import json
import base64
import array
import os
import tempfile
import subprocess
import sys
import types
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

# The interpreter gate loads before this file, so set the home before child startup.
if os.environ.get("SPENDGUARD_EMBED_TEST_CHILD") != "1":
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-embed-test-") as home:
        env = dict(os.environ, SPENDGUARD_HOME=home, SPENDGUARD_EMBED_TEST_CHILD="1",
                   SPENDGUARD_TEST_ISOLATED="1", SPENDGUARD_NO_AUTOINSTALL="1")
        raise SystemExit(subprocess.call([sys.executable, __file__], env=env))

from spendguard.generate.execution import embeddings  # noqa: E402
from spendguard.store.call_corpus import callio, BatchTerminalError, BatchNotFinishedError  # noqa: E402
from spendguard.manage.admission.budget_ledger_access import _ledger  # noqa: E402
from spendguard.store.spend_search.ledger_read import read_spend_events  # noqa: E402

_FIXTURE = Path(__file__).parent / "fixtures" / "synthetic_embed_batch_output.jsonl"
_RECORDED_OUTPUT_ENV = "SPENDGUARD_RECORDED_EMBED_BATCH_OUTPUT"
_INTENT = "test:collect-embedding"
_MODEL = "text-embedding-3-small"
_BATCH = "batch-test"
_OUTPUT = "output-test"
_LARGE_ROWS = 20000
_DUPLICATE_ERROR_ROWS = 5000
# Measured streaming peak was 568 KB; materializing the same rows used 1.88 MB.
_MAX_DUPLICATE_ERROR_BUFFER_BYTES = 1024 * 1024
_VENDOR_ERRORS = {"object": "list", "data": [{"code": "batch_failed", "message": "complete vendor reason"}]}


class EmbedStreamingResponse:
    def __init__(self, path, counter):
        self.path = path
        self.counter = counter

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_lines(self):
        with self.path.open() as stream:
            for line in stream:
                self.counter["read"] += 1
                yield line


class EmbedBatchClient:
    def __init__(self, path, state="completed", errors=None):
        self.counter = {"read": 0, "downloads": 0}
        self.batch = types.SimpleNamespace(id=_BATCH, status=state, endpoint="/v1/embeddings",
                                           output_file_id=_OUTPUT if state == "completed" else None,
                                           errors=errors, request_counts=None)
        self.batches = types.SimpleNamespace(retrieve=lambda _: self.batch)
        self.files = types.SimpleNamespace(with_streaming_response=types.SimpleNamespace(content=self.content))
        self.path = path

    def content(self, _):
        self.counter["downloads"] += 1
        return EmbedStreamingResponse(self.path, self.counter)


class EmbedBatchContractTests(unittest.TestCase):
    def collect_rows(self, client):
        with patch.object(callio, "_oai_client", return_value=client):
            return list(embeddings.collect_embed_batch(_BATCH, intent=_INTENT, model=_MODEL))

    def assert_embed_output_matches_source(self, path):
        client = EmbedBatchClient(path)
        rows = self.collect_rows(client)
        with path.open() as source:
            source_rows = [json.loads(line) for line in source if line.strip()]
        self.assertTrue(source_rows, "output must contain at least one row")
        self.assertEqual(rows.pop()[2]["error"], "MISSING_UNKNOWN")
        self.assertEqual(len(rows), len(source_rows))
        self.assertEqual([row[0] for row in rows], [row["custom_id"] for row in source_rows])
        self.assertEqual(client.counter["downloads"], 1)
        return rows

    def test_synthetic_embed_fixture_rows_and_anomalies(self):
        rows = self.assert_embed_output_matches_source(_FIXTURE)
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0], ("embed-ok", [0.125, -0.5, 1.0],
                                   {"usage": {"prompt_tokens": 3, "total_tokens": 3}}))
        self.assertEqual(rows[1][0:2], ("embed-error", None))
        self.assertIn("input rejected", str(rows[1][2]["error"]))
        for row in rows[2:]:
            self.assertIsNone(row[1])
            self.assertIn("error", row[2])

    def test_embed_error_files_partial_status_and_reconciliation(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-embed-files-") as directory:
            root = Path(directory)
            output = root / "output"
            errors = root / "errors"
            inputs = root / "inputs"
            output.write_text(json.dumps({"custom_id": "ok", "response": {"status_code": 200,
                              "body": {"data": [{"embedding": [1.0]}]}}, "error": None}) + "\n")
            errors.write_text(json.dumps({"custom_id": "bad", "response": None,
                              "error": {"message": "rejected"}}) + "\n")
            inputs.write_text("".join(json.dumps({"custom_id": cid}) + "\n"
                                      for cid in ("ok", "bad", "absent")))
            client = EmbedBatchClient(output)
            client.batch.error_file_id = "error"
            client.batch.input_file_id = "input"
            client.batch.request_counts = types.SimpleNamespace(total=3)
            paths = {_OUTPUT: output, "error": errors, "input": inputs}
            client.content = lambda file_id: EmbedStreamingResponse(paths[file_id], client.counter)
            client.files.with_streaming_response.content = client.content
            rows = self.collect_rows(client)
            self.assertEqual(rows, [("ok", [1.0], {"usage": {}}),
                                    ("bad", None, {"error": "rejected"}),
                                    ("absent", None, {"error": "MISSING", "state": "INCOMPLETE"})])
            client.batch.output_file_id = None
            client.batch.input_file_id = None
            client.batch.request_counts = None
            self.assertEqual(self.collect_rows(client)[0], ("bad", None, {"error": "rejected"}))
            client.batch.output_file_id = _OUTPUT
            client.batch.input_file_id = "input"
            client.batch.status = "expired"
            client.batch.errors = _VENDOR_ERRORS
            iterator = self.iterate_rows(client)
            self.assertEqual(next(iterator)[0], "ok")
            self.assertEqual(next(iterator)[0], "bad")
            self.assertEqual(next(iterator)[0], "absent")
            with self.assertRaises(BatchTerminalError) as caught:
                next(iterator)
            self.assertEqual((caught.exception.yielded, caught.exception.failed, caught.exception.missing), (2, 1, 1))
            self.assertEqual(caught.exception.reason, _VENDOR_ERRORS)

    def iterate_rows(self, client):
        with patch.object(callio, "_oai_client", return_value=client):
            yield from embeddings.collect_embed_batch(_BATCH, intent=_INTENT, model=_MODEL)

    def test_embed_base64_multi_item_and_http_failure(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-embed-enc-") as directory:
            path = Path(directory) / "rows"
            encoded = base64.b64encode(array.array("f", [0.5, -1.0]).tobytes()).decode()
            bodies = [
                {"custom_id": "base64", "response": {"status_code": 200, "body": {"data": [{"embedding": encoded}]}}},
                {"custom_id": "multi", "response": {"status_code": 200, "body": {"data": [{"embedding": [1]}, {"embedding": [2]}]}}},
                {"custom_id": "status", "response": {"status_code": 400, "body": {"data": [{"embedding": [3]}]}}},
                {"custom_id": "both", "response": {"status_code": 200, "body": {"data": [{"embedding": [4]}]}},
                 "error": {"message": "also error"}},
            ]
            path.write_text("".join(json.dumps(row) + "\n" for row in bodies))
            rows = self.collect_rows(EmbedBatchClient(path))
            self.assertEqual(rows[0], ("base64", [0.5, -1.0], {"usage": {}}))
            self.assertEqual(rows[1][2]["body"], bodies[1]["response"]["body"])
            self.assertIsNone(rows[1][1])
            self.assertIsNone(rows[2][1])
            self.assertEqual(rows[2][2]["response"], bodies[2]["response"])
            self.assertEqual(rows[3][2]["row"], bodies[3])

    def test_embed_unavailable_or_malformed_inputs_preserve_paid_rows(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-embed-input-") as directory:
            root = Path(directory)
            output, errors, inputs = (root / name for name in ("output", "errors", "inputs"))
            output.write_text(json.dumps({"custom_id": "ok", "response": {"body": {"data": [{"embedding": [1]}]}}}) + "\n")
            errors.write_text(json.dumps({"custom_id": "bad", "error": {"message": "rejected"}}) + "\n")
            client = EmbedBatchClient(output)
            client.batch.error_file_id, client.batch.input_file_id = "error", "input"
            paths = {_OUTPUT: output, "error": errors, "input": inputs}
            client.files.with_streaming_response.content = lambda file_id: EmbedStreamingResponse(paths[file_id], client.counter)
            for input_text in (None, '{invalid', json.dumps({"custom_id": "absent"}) + "\n{invalid"):
                with self.subTest(input_text=input_text):
                    if input_text is None:
                        inputs.unlink(missing_ok=True)
                    else:
                        inputs.write_text(input_text)
                    rows = self.collect_rows(client)
                    self.assertEqual([row[0] for row in rows], ["ok", "bad", None])
                    self.assertEqual(rows[-1][2]["error"], "MISSING_UNKNOWN")
                    self.assertTrue(rows[-1][2]["reason"])

    def test_embed_cross_file_duplicate_preserves_both_vendor_rows_once(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-embed-duplicate-") as directory:
            root = Path(directory)
            output, errors, inputs = (root / name for name in ("output", "errors", "inputs"))
            output_row = {"custom_id": "same", "response": {"body": {"data": [{"embedding": [1]}]}}}
            error_row = {"custom_id": "same", "error": {"message": "rejected"}, "vendor_detail": "whole"}
            output.write_text((json.dumps(output_row) + "\n") * 2)
            errors.write_text(json.dumps(error_row) + "\n")
            inputs.write_text(json.dumps({"custom_id": "same"}) + "\n")
            client = EmbedBatchClient(output)
            client.batch.error_file_id, client.batch.input_file_id = "error", "input"
            paths = {_OUTPUT: output, "error": errors, "input": inputs}
            client.files.with_streaming_response.content = lambda file_id: EmbedStreamingResponse(paths[file_id], client.counter)
            rows = self.collect_rows(client)
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(row[1] is None for row in rows))
            self.assertEqual([row[2]["row"] for row in rows], [output_row, output_row, error_row])

    def test_duplicate_error_row_memory_is_bounded(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-embed-memory-") as directory:
            root = Path(directory)
            output, errors, inputs = (root / name for name in ("output", "errors", "inputs"))
            output.write_text(json.dumps({"custom_id": "same", "response": {"body": {"data": [{"embedding": [1]}]}}}) + "\n")
            error_row = json.dumps({"custom_id": "same", "error": {"message": "rejected"}}) + "\n"
            with errors.open("w") as stream:
                for _ in range(_DUPLICATE_ERROR_ROWS):
                    stream.write(error_row)
            inputs.write_text(json.dumps({"custom_id": "same"}) + "\n")
            client = EmbedBatchClient(output)
            client.batch.error_file_id, client.batch.input_file_id = "error", "input"
            paths = {_OUTPUT: output, "error": errors, "input": inputs}
            client.files.with_streaming_response.content = lambda file_id: EmbedStreamingResponse(paths[file_id], client.counter)
            tracemalloc.start()
            try:
                count = sum(1 for _ in self.iterate_rows(client))
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertEqual(count, _DUPLICATE_ERROR_ROWS + 1)
            self.assertLess(peak, _MAX_DUPLICATE_ERROR_BUFFER_BYTES)

    def test_embed_vendor_file_failures_preserve_other_paid_rows(self):
        class EmbedBrokenResponse(EmbedStreamingResponse):
            def iter_lines(self):
                yield from super().iter_lines()
                raise OSError("vendor stream interrupted")

        with tempfile.TemporaryDirectory(prefix="spendguard-agent-embed-stream-failure-") as directory:
            root = Path(directory)
            output, errors, inputs = (root / name for name in ("output", "errors", "inputs"))
            output.write_text(json.dumps({"custom_id": "ok", "response": {"body": {"data": [{"embedding": [1]}]}}}) + "\n")
            errors.write_text(json.dumps({"custom_id": "bad", "error": {"message": "rejected"}}) + "\n")
            inputs.write_text(''.join(json.dumps({"custom_id": cid}) + "\n" for cid in ("ok", "bad")))
            client = EmbedBatchClient(output)
            client.batch.error_file_id, client.batch.input_file_id = "error", "input"
            paths = {_OUTPUT: output, "error": errors, "input": inputs}
            for broken_id in (_OUTPUT, "error"):
                with self.subTest(broken_id=broken_id):
                    client.files.with_streaming_response.content = lambda file_id, broken=broken_id: (
                        EmbedBrokenResponse if file_id == broken else EmbedStreamingResponse
                    )(paths[file_id], client.counter)
                    rows = self.collect_rows(client)
                    self.assertEqual([row[0] for row in rows if row[0]], ["ok", "bad"])
                    markers = [row[2] for row in rows if row[2].get("error") == "VENDOR_FILE_INCOMPLETE"]
                    self.assertEqual(len(markers), 1)
                    self.assertEqual(markers[0]["file_id"], broken_id)
                    self.assertIn("vendor stream interrupted", markers[0]["reason"])

    def test_recorded_vendor_embed_output(self):
        path = os.environ.get(_RECORDED_OUTPUT_ENV)
        if not path:
            self.skipTest(f"set {_RECORDED_OUTPUT_ENV} to a recorded vendor JSONL output")
        self.assert_embed_output_matches_source(Path(path))

    def test_embed_unfinished_and_terminal_reasons(self):
        for state in ("validating", "in_progress", "finalizing"):
            with self.subTest(state=state):
                with self.assertRaises(BatchNotFinishedError) as caught:
                    self.collect_rows(EmbedBatchClient(_FIXTURE, state))
                self.assertIn(state, str(caught.exception))
                self.assertEqual(getattr(caught.exception, "state", None), state)
                self.assertNotEqual(type(caught.exception), Exception)
        for state in ("failed", "expired", "cancelled"):
            with self.subTest(state=state):
                with self.assertRaises(BatchTerminalError) as caught:
                    self.collect_rows(EmbedBatchClient(_FIXTURE, state, _VENDOR_ERRORS))
                self.assertEqual(getattr(caught.exception, "state", None), state)
                self.assertIn("complete vendor reason", str(caught.exception))
                self.assertEqual(getattr(caught.exception, "reason", None), _VENDOR_ERRORS)

    def test_chat_collector_preserves_main_behavior(self):
        client = EmbedBatchClient(_FIXTURE)
        self.assertEqual(len(list(callio.guarded_collect(_BATCH, _INTENT, _MODEL, client=client))), 5)

    def test_vendor_endpoint_required(self):
        client = EmbedBatchClient(_FIXTURE)
        for endpoint in (None, "/v1/chat/completions"):
            client.batch.endpoint = endpoint
            with self.assertRaises(ValueError):
                self.collect_rows(client)

    def test_embed_large_output_is_streamed_and_repeat_has_no_spend(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-embed-stream-") as directory:
            path = Path(directory) / "large.jsonl"
            row = json.dumps({"custom_id": "row", "response": {"body": {
                "data": [{"embedding": [0.1, 0.2]}], "usage": {}}}, "error": None}) + "\n"
            with path.open("w") as stream:
                for _ in range(_LARGE_ROWS):
                    stream.write(row)
            client = EmbedBatchClient(path)
            before = callio.count_rows(_INTENT, _MODEL)
            _ledger()  # Initialize the isolated money ledger before comparing its event rows.
            spend_before = read_spend_events()
            with patch.object(callio, "_oai_client", return_value=client):
                iterator = embeddings.collect_embed_batch(_BATCH, intent=_INTENT, model=_MODEL)
                first = next(iterator)
                self.assertEqual(client.counter["read"], 1, "collector consumed output ahead of the first row")
                self.assertEqual(first[1], [0.1, 0.2])
                self.assertEqual(sum(1 for _ in iterator), _LARGE_ROWS)
                second = embeddings.collect_embed_batch(_BATCH, intent=_INTENT, model=_MODEL)
                self.assertEqual(next(second), first)
                self.assertEqual(sum(1 for _ in second), _LARGE_ROWS)
            self.assertEqual(callio.count_rows(_INTENT, _MODEL), before)
            self.assertEqual(read_spend_events(), spend_before)
            self.assertEqual(client.counter["downloads"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
