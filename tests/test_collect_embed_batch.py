"""Offline contract for streaming embedding Batch API results; run this file directly."""
import json
import os
import tempfile
import subprocess
import sys
import types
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
from spendguard.store.call_corpus import callio  # noqa: E402
from spendguard.manage.admission.budget_ledger_access import _ledger  # noqa: E402
from spendguard.store.spend_search.ledger_read import read_spend_events  # noqa: E402

_FIXTURE = Path(__file__).parent / "fixtures" / "synthetic_embed_batch_output.jsonl"
_RECORDED_OUTPUT_ENV = "SPENDGUARD_RECORDED_EMBED_BATCH_OUTPUT"
_INTENT = "test:collect-embedding"
_MODEL = "text-embedding-3-small"
_BATCH = "batch-test"
_OUTPUT = "output-test"
_LARGE_ROWS = 20000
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
        self.assertEqual(len(rows), len(source_rows))
        for source_row, (custom_id, vector, info) in zip(source_rows, rows, strict=True):
            self.assertEqual(custom_id, source_row["custom_id"])
            error = source_row.get("error")
            body = (source_row.get("response") or {}).get("body") or {}
            data = body.get("data")
            valid = (not error and isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict)
                     and isinstance(data[0].get("embedding"), list)
                     and all(isinstance(value, (int, float)) and not isinstance(value, bool)
                             for value in data[0]["embedding"]))
            if valid:
                self.assertEqual(vector, data[0]["embedding"])
                self.assertEqual(info, {"usage": body.get("usage", {})})
            else:
                self.assertIsNone(vector)
                self.assertIn("error", info)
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

    def test_recorded_vendor_embed_output(self):
        path = os.environ.get(_RECORDED_OUTPUT_ENV)
        if not path:
            self.skipTest(f"set {_RECORDED_OUTPUT_ENV} to a recorded vendor JSONL output")
        self.assert_embed_output_matches_source(Path(path))

    def test_embed_unfinished_and_terminal_reasons(self):
        for state in ("validating", "in_progress", "finalizing"):
            with self.subTest(state=state):
                with self.assertRaises(callio.BatchNotFinishedError) as caught:
                    self.collect_rows(EmbedBatchClient(_FIXTURE, state))
                self.assertIn(state, str(caught.exception))
                self.assertEqual(getattr(caught.exception, "state", None), state)
                self.assertNotEqual(type(caught.exception), Exception)
        for state in ("failed", "expired", "cancelled"):
            with self.subTest(state=state):
                with self.assertRaises(callio.BatchTerminalError) as caught:
                    self.collect_rows(EmbedBatchClient(_FIXTURE, state, _VENDOR_ERRORS))
                self.assertEqual(getattr(caught.exception, "state", None), state)
                self.assertIn("complete vendor reason", str(caught.exception))
                self.assertEqual(getattr(caught.exception, "reason", None), _VENDOR_ERRORS)

    def test_chat_collector_refuses_embedding_batch(self):
        client = EmbedBatchClient(_FIXTURE)
        with self.assertRaisesRegex(Exception, "collect_embed_batch"):
            list(callio.guarded_collect(_BATCH, _INTENT, _MODEL, client=client))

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
                self.assertEqual(sum(1 for _ in iterator), _LARGE_ROWS - 1)
                second = embeddings.collect_embed_batch(_BATCH, intent=_INTENT, model=_MODEL)
                self.assertEqual(next(second), first)
                self.assertEqual(sum(1 for _ in second), _LARGE_ROWS - 1)
            self.assertEqual(callio.count_rows(_INTENT, _MODEL), before)
            self.assertEqual(read_spend_events(), spend_before)
            self.assertEqual(client.counter["downloads"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
