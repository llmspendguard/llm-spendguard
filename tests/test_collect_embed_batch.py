"""Offline contract for streaming embedding Batch API results; run this file directly."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-collect-embed-batch-", enabled=__name__ == "__main__")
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
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-embed-test-") as directory:
        root = Path(directory)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()
        env = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(root / "spendguard"),
                   SPENDGUARD_TEST_ISOLATED="1", SPENDGUARD_NO_AUTOINSTALL="1", SPENDGUARD_EMBED_TEST_CHILD="1")
        raise SystemExit(subprocess.call([sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
                                         env=env, cwd=work))

from spendguard.generate.execution import embeddings  # noqa: E402
from spendguard.store.call_corpus import callio, BatchNotFinishedError  # noqa: E402
from spendguard.store.call_corpus.batch_result_interpretation import EmbedCollectionVerdict  # noqa: E402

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
    def collect_case(self, output_rows, request_rows, error_rows=(), broken=None, stream_only=False):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-embed-index-") as directory:
            root = Path(directory)
            payloads = {"output": output_rows, "input": request_rows, "error": error_rows}
            paths = {}
            for name, rows in payloads.items():
                path = root / name
                with path.open("w") as stream:
                    for row in rows:
                        stream.write((json.dumps(row) if not isinstance(row, str) else row) + "\n")
                paths[name] = path
            client = EmbedBatchClient(paths["output"])
            client.batch.output_file_id = "output"
            client.batch.error_file_id = "error"
            client.batch.input_file_id = "input"
            class InterruptedResponse(EmbedStreamingResponse):
                def iter_lines(self):
                    yield from super().iter_lines()
                    raise OSError("interrupted")
            def open_test_stream(name):
                client.counter["downloads"] += 1
                return (InterruptedResponse if name == broken else EmbedStreamingResponse)(paths[name], client.counter)
            client.files.with_streaming_response.content = open_test_stream
            with patch.object(callio, "_oai_client", return_value=client):
                iterator = embeddings.collect_embed_batch(_BATCH, intent=_INTENT, model=_MODEL)
                rows = []
                count = 0
                verdict = None
                for item in iterator:
                    if isinstance(item, EmbedCollectionVerdict):
                        self.assertIsNone(verdict)
                        verdict = item.details
                    else:
                        self.assertIsNone(verdict, "verdict must follow the final row")
                        count += 1
                        if not stream_only:
                            rows.append(item)
                self.assertEqual(client.counter["downloads"], len(payloads))
                self.assertEqual(client.counter["read"], sum(map(len, payloads.values())))
                self.assertIsNotNone(verdict)
                return verdict, count if stream_only else rows

    @staticmethod
    def vendor_row(cid, indexes=(0,), status=200):
        return {"custom_id": cid, "response": {"status_code": status, "body": {
            "data": [{"index": i, "embedding": [float(i + 1)]} for i in indexes]}}}

    @staticmethod
    def request_row(cid, value="text"):
        return {"custom_id": cid, "body": {"input": value}}

    def test_complete_single_and_multi_index_order(self):
        requests = [self.request_row("one"), self.request_row("many", ["a", "b"])]
        verdict, rows = self.collect_case([self.vendor_row("one"), self.vendor_row("many", (1, 0))], requests)
        self.assertEqual(verdict["state"], "COMPLETE")
        self.assertEqual(rows, [("one", [1.0], {"usage": {}}),
                                ("many", [1.0], {"usage": {}, "index": 0}),
                                ("many", [2.0], {"usage": {}, "index": 1})])

    def test_embed_row_resource_failures_are_atomic(self):
        from spendguard.generate.execution import embed_batch_collection, embed_batch_verdict

        identifiers = ("first", "middle", "last")
        requests = [self.request_row(cid, ["a", "b"]) for cid in identifiers]
        outputs = [self.vendor_row(cid, (0, 1)) for cid in identifiers]
        for module, name, code in (
            (embed_batch_verdict, "_prepare_one_embed_row", "EMBED_ROW_RESOURCE_FAILURE"),
            (embed_batch_collection, "_decode_embed_emission_group", "EMBED_EMISSION_RESOURCE_FAILURE"),
        ):
            original = getattr(module, name)
            for target in identifiers:
                for exception in (MemoryError, RecursionError, OverflowError):
                    def fail_selected(*args, _module=module, _target=target, _exception=exception,
                                      _original=original, **kwargs):
                        cid = args[3] if _module is embed_batch_verdict else args[2]
                        if cid == _target:
                            raise _exception("injected")
                        return _original(*args, **kwargs)
                    with self.subTest(name=name, target=target, exception=exception), patch.object(
                            module, name, side_effect=fail_selected):
                        verdict, rows = self.collect_case(outputs, requests)
                        self.assertEqual(verdict["state"], "INCOMPLETE")
                        self.assertIn({"code": code, "count": 1}, verdict["reasons"])
                        selected = [row for row in rows if row[0] == target]
                        self.assertEqual(selected, [(target, None, {"error": code, "reason": exception.__name__})])
                        self.assertEqual(len(rows), 2 * (len(identifiers) - 1) + 1)

    def test_embed_readback_decodes_each_vendor_row_once(self):
        from spendguard.generate.execution import embed_batch_verdict
        original = json.loads
        row = self.vendor_row("many", (0, 1))
        body = row["response"]["body"]
        decoded = []
        def track_row_decode(value, *args, **kwargs):
            result = original(value, *args, **kwargs)
            if result == row or result == body:
                decoded.append(result)
            return result
        prepare = embed_batch_verdict._prepare_one_embed_row
        def track_prepare(*args, **kwargs):
            with patch.object(embed_batch_verdict.json, "loads", side_effect=track_row_decode):
                return prepare(*args, **kwargs)
        with patch.object(embed_batch_verdict, "_prepare_one_embed_row", side_effect=track_prepare):
            verdict, rows = self.collect_case([row], [self.request_row("many", ["a", "b"])])
        self.assertEqual(verdict["state"], "COMPLETE")
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(decoded), 1)

    def test_embed_request_evidence_serialization_resource_failure_is_typed(self):
        from spendguard.generate.execution import embed_batch_collection, embed_batch_verdict

        prepare = embed_batch_verdict._prepare_embed_collection
        dumps = json.dumps
        for code, requests in (
            ("INVALID_REQUEST_ROW", ["{invalid"]),
            ("DUPLICATE_REQUEST_ID", [self.request_row("duplicate")] * 2),
        ):
            for exception in (MemoryError, RecursionError, OverflowError):
                def fail_evidence(value, *args, _code=code, _exception=exception, **kwargs):
                    if isinstance(value, dict) and value.get("error") == _code:
                        raise _exception("injected")
                    return dumps(value, *args, **kwargs)
                def prepare_with_failure(*args, **kwargs):
                    with patch.object(embed_batch_verdict.json, "dumps", side_effect=fail_evidence):
                        return prepare(*args, **kwargs)
                with self.subTest(code=code, exception=exception), patch.object(
                        embed_batch_collection, "_prepare_embed_collection", side_effect=prepare_with_failure):
                    verdict, rows = self.collect_case([], requests)
                    self.assertEqual(rows, [])
                    self.assertEqual(verdict["state"], "INCOMPLETE")
                    self.assertEqual(verdict["reasons"][0]["code"], "INDEX_FAILURE")
                    self.assertIn(exception.__name__, verdict["reasons"][0]["reason"])

    def test_mixed_encoding_and_single_element_list_index(self):
        import base64
        row = self.vendor_row("mixed", (0, 1))
        row["response"]["body"]["data"][1]["embedding"] = base64.b64encode(b"vector").decode()
        single = self.vendor_row("single")
        verdict, rows = self.collect_case([row, single], [self.request_row("mixed", ["a", "b"]),
                                                            self.request_row("single", ["a"])])
        self.assertEqual(verdict["counts"]["unsupported_vector_encoding"], 1)
        self.assertEqual(rows, [("single", [1.0], {"usage": {}})])
        rule = ("Info includes index when a response contains more than one vector; "
                "a single-vector response omits index, including for a one-element input list.")
        help_result = subprocess.run([str(Path(sys.executable).parent / "spendguard"),
                                      "collect-embed-batch", "--help"], capture_output=True, text=True, check=True)
        self.assertIn(rule, " ".join(help_result.stdout.split()))
        self.assertIn(rule, (Path(__file__).parents[1] / "docs" / "CAPABILITY_REFERENCE.md").read_text())

    def test_global_anomalies_retain_whole_rows(self):
        duplicate = self.vendor_row("dup")
        conflict = self.vendor_row("both")
        unknown = self.vendor_row("unknown")
        malformed = {"response": {"status_code": 200}, "tail": "whole"}
        error = {"custom_id": "both", "error": {"message": "bad"}, "tail": "whole"}
        verdict, rows = self.collect_case([duplicate, duplicate, conflict, unknown, malformed],
                                         [self.request_row("dup"), self.request_row("both")], [error])
        self.assertEqual(verdict["state"], "INCOMPLETE")
        self.assertEqual(verdict["counts"]["anomalies"], 6)
        self.assertTrue(all(vector is None for _, vector, _ in rows))
        self.assertEqual([info["row"] for _, _, info in rows], [duplicate, duplicate, conflict, error, unknown, malformed])

    def test_invalid_status_and_index_shapes(self):
        for indexes, status, request in [((0,), None, "x"), ((0,), 400, "x"),
                                         ((0, 0), 200, ["a", "b"]), ((0, 2), 200, ["a", "b"]),
                                         ((0,), 200, ["a", "b"])]:
            with self.subTest(indexes=indexes, status=status, request=request):
                row = self.vendor_row("x", indexes, status)
                verdict, rows = self.collect_case([row], [self.request_row("x", request)])
                self.assertEqual(verdict["state"], "INCOMPLETE")
                self.assertIsNone(rows[0][1])
                self.assertEqual(rows[0][2]["row"], row)

    def test_unreadable_files_and_missing_are_incomplete_before_emission(self):
        for broken, expected in [("output", "VENDOR_FILE_UNREADABLE"), ("error", "VENDOR_FILE_UNREADABLE"),
                                 ("input", "REQUEST_FILE_UNREADABLE")]:
            with self.subTest(broken=broken):
                verdict, rows = self.collect_case([self.vendor_row("x")], [self.request_row("x")], broken=broken)
                self.assertEqual(verdict["state"], "INCOMPLETE")
                self.assertIn(expected, [reason["code"] for reason in verdict["reasons"]])
                self.assertIsNone(verdict["counts"]["missing"])
                self.assertIn("MISSING_UNKNOWN", [reason["code"] for reason in verdict["reasons"]])
                self.assertEqual(rows[0][1], [1.0])
        verdict, rows = self.collect_case([self.vendor_row("x")], ["{invalid", self.request_row("x")])
        self.assertEqual(verdict["state"], "INCOMPLETE")
        self.assertIn("REQUEST_FILE_UNREADABLE", [reason["code"] for reason in verdict["reasons"]])
        self.assertTrue(any(vector == [1.0] for _, vector, _ in rows))
        verdict, rows = self.collect_case([], [self.request_row("missing")])
        self.assertEqual(verdict["counts"]["missing"], 1)
        self.assertEqual(rows[0][2]["error"], "MISSING")

    def test_base64_vector_and_endpoint_lifecycle(self):
        import array
        import base64
        encoded = base64.b64encode(array.array("f", [0.5, -1.0]).tobytes()).decode()
        row = self.vendor_row("encoded")
        row["response"]["body"]["data"][0]["embedding"] = encoded
        verdict, rows = self.collect_case([row], [self.request_row("encoded")])
        self.assertEqual(verdict["state"], "INCOMPLETE")
        self.assertEqual(rows, [])
        self.assertEqual(verdict["counts"]["unsupported_vector_encoding"], 1)
        self.assertIn("UNSUPPORTED_VECTOR_ENCODING", [reason["code"] for reason in verdict["reasons"]])
        client = EmbedBatchClient(_FIXTURE)
        with patch.object(callio, "_oai_client", return_value=client):
            client.batch.endpoint = "/v1/chat/completions"
            with self.assertRaises(ValueError):
                list(embeddings.collect_embed_batch(_BATCH, intent=_INTENT))
            client.batch.endpoint = "/v1/embeddings"
            client.batch.status = "in_progress"
            with self.assertRaises(BatchNotFinishedError):
                list(embeddings.collect_embed_batch(_BATCH, intent=_INTENT))
            client.batch.status = "expired"
            client.batch.errors = _VENDOR_ERRORS
            verdict = list(embeddings.collect_embed_batch(_BATCH, intent=_INTENT))[-1].details
            self.assertEqual(verdict["state"], "INCOMPLETE")
            self.assertIn("BATCH_TERMINAL", [reason["code"] for reason in verdict["reasons"]])

    def test_large_duplicate_index_has_bounded_memory(self):
        import tracemalloc
        row = self.vendor_row("duplicate")
        tracemalloc.start()
        try:
            verdict, rows = self.collect_case([row] * _DUPLICATE_ERROR_ROWS, [self.request_row("duplicate")],
                                              stream_only=True)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(verdict["counts"]["anomalies"], _DUPLICATE_ERROR_ROWS)
        self.assertEqual(rows, _DUPLICATE_ERROR_ROWS)
        self.assertLess(peak, _MAX_DUPLICATE_ERROR_BUFFER_BYTES)

    def test_late_index_read_failure_reaches_every_surface(self):
        import contextlib
        import io
        import sqlite3
        from spendguard.interface.capability_cli_callable_generation import (
            invoke_callable_cli_command, registered_callable_cli_commands,
        )
        from spendguard.interface.capability_surface_generation import capture_capability_tool_call

        real_connect = sqlite3.connect

        class EmbedFailingReadIndex:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, statement, *args):
                cursor = self.connection.execute(statement, *args)
                if statement.startswith("SELECT DISTINCT seq, cid FROM emissions ORDER BY "):
                    def interrupted_rows():
                        yield next(iter(cursor))
                        raise sqlite3.OperationalError("late index read failure")
                    return interrupted_rows()
                return cursor

            def __getattr__(self, name):
                return getattr(self.connection, name)

        with tempfile.TemporaryDirectory(prefix="spendguard-agent-index-read-") as directory:
            root = Path(directory)
            output = root / "output"
            request = root / "request"
            output.write_text("".join(json.dumps(self.vendor_row(cid)) + "\n" for cid in ("one", "two")))
            request.write_text("".join(json.dumps(self.request_row(cid)) + "\n" for cid in ("one", "two")))
            client = EmbedBatchClient(output)
            client.batch.input_file_id = "request"
            client.batch.error_file_id = None
            client.files.with_streaming_response.content = lambda name: EmbedStreamingResponse(
                request if name == "request" else output, client.counter)
            with patch.object(callio, "_oai_client", return_value=client), patch(
                    "spendguard.generate.execution.embed_batch_collection.sqlite3.connect",
                    side_effect=lambda *args, **kwargs: EmbedFailingReadIndex(real_connect(*args, **kwargs))):
                api = list(embeddings.collect_embed_batch(_BATCH, intent=_INTENT))
                self.assertEqual(api[0][0], "one")
                self.assertIsInstance(api[-1], EmbedCollectionVerdict)
                expected = api[-1].details
                self.assertEqual(expected["state"], "INCOMPLETE")
                self.assertEqual(expected["reasons"][-1]["code"], "INDEX_FAILURE")
                _, variant = registered_callable_cli_commands()["collect-embed-batch"]
                mcp = capture_capability_tool_call(variant, {"batch_id": _BATCH, "intent": _INTENT,
                                                             "output_path": str(root / "mcp")})
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    found, exit_code = invoke_callable_cli_command("collect-embed-batch", [
                        "--batch-id", _BATCH, "--intent", _INTENT, "--output-path", str(root / "cli")])
                cli = json.loads(stdout.getvalue())
            self.assertTrue(found)
            self.assertEqual(exit_code, 1)
            for surface in (mcp, cli):
                self.assertEqual(surface["state"], expected["state"])
                self.assertEqual(surface["reasons"], expected["reasons"])
                self.assertEqual(surface["counts"], expected["counts"])

    def test_reconciliation_propagates_unreadable_input(self):
        from spendguard.store.call_corpus import batch_result_interpretation as interpretation

        failure = OSError("request input read failed")
        reconciliation = {"missing": 0}
        with patch.object(interpretation, "stream_missing_embed_ids", side_effect=failure):
            with self.assertRaises(OSError) as caught:
                list(interpretation.stream_embed_reconciliation(None, None, None, reconciliation))
        self.assertIs(caught.exception, failure)
        self.assertIsNone(reconciliation["missing"])

    def test_vendor_error_equal_to_former_control_marker_is_data(self):
        for marker in ("COLLECTION_VERDICT", "MISSING_UNKNOWN", "VENDOR_FILE_INCOMPLETE"):
            with self.subTest(marker=marker):
                row = {"custom_id": "one", "error": marker}
                verdict, rows = self.collect_case([], [self.request_row("one")], [row])
                self.assertEqual(verdict["state"], "INCOMPLETE")
                self.assertEqual(rows, [("one", None, {"error": marker, "response": {}, "row": row})])

    def test_chat_collector_preserves_main_behavior(self):
        # The same success, error and anomaly fixtures as origin/main's test_guarded_collect.
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-chat-fixture-") as directory:
            path = Path(directory) / "output"
            successes = [json.dumps({"custom_id": f"req-{i}", "response": {"status_code": 200, "body": {
                "choices": [{"message": {"role": "assistant", "content": f"desc {i}"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 5}}}, "error": None}) for i in range(1000)]
            error = json.dumps({"custom_id": "req-boom", "response": None,
                                "error": {"code": "bad", "message": "context length exceeded"}})
            anomalies = ['{"custom_id":"req-cut","response":',
                         json.dumps({"response": {"body": {"choices": []}}})]
            path.write_text("\n".join(successes + [error] + anomalies) + "\n")
            client = EmbedBatchClient(path)
            expected = [(f"req-{i}", f"desc {i}", {"prompt_tokens": 3, "completion_tokens": 5})
                        for i in range(1000)]
            expected += [("req-boom", None, {"error": "context length exceeded",
                                                "provider_error": json.loads(error)["error"]}),
                         (None, None, {"error": "unparseable batch output line", "raw": anomalies[0] + "\n"}),
                         (None, None, {"error": "batch output row missing custom_id", "raw": anomalies[1] + "\n"})]
            self.assertEqual(list(callio.guarded_collect(_BATCH, _INTENT, _MODEL, client=client)), expected)



if __name__ == "__main__":
    unittest.main(verbosity=2)
