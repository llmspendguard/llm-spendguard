"""Resource failures propagate through the file API, CLI subprocess, and MCP."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-embed-batch-resource-surfaces-")
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

_CHILD = "SPENDGUARD_RESOURCE_SURFACE_CHILD"
_STAGE = "SPENDGUARD_RESOURCE_SURFACE_STAGE"
_DESTINATION = "SPENDGUARD_RESOURCE_SURFACE_DESTINATION"
_TARGET = "SPENDGUARD_RESOURCE_SURFACE_TARGET"
_FAILURE = "SPENDGUARD_RESOURCE_SURFACE_FAILURE"
_IDENTIFIER = "surface-row"
_IDENTIFIERS = ("surface-first", "surface-middle", "surface-last")
_FAILURES = (MemoryError, RecursionError, OverflowError, OSError)
_BATCH = "surface-batch"
_INTENT = "test:resource-surface"
_STAGES = {
    "readback": "EMBED_ROW_RESOURCE_FAILURE",
    "emission": "EMBED_EMISSION_RESOURCE_FAILURE",
    "serialization": "EMBED_SERIALIZATION_RESOURCE_FAILURE",
}

if os.environ.get(_CHILD) is None:
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-resource-surface-home-") as directory:
        root = Path(directory)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()
        env = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(root / "spendguard"),
                   SPENDGUARD_TEST_ISOLATED="1", SPENDGUARD_NO_AUTOINSTALL="1", **{_CHILD: "test"})
        raise SystemExit(subprocess.call([sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
                                         env=env, cwd=work))

os.environ["SPENDGUARD_EMBED_TEST_CHILD"] = "1"
import test_collect_embed_batch as fixtures  # noqa: E402
from spendguard.generate.execution import embed_batch_collection, embed_batch_verdict  # noqa: E402
from spendguard.interface.capability_cli_dispatch_generation import write_embed_batch_jsonl  # noqa: E402
from spendguard.interface.capability_cli_callable_generation import registered_callable_cli_commands  # noqa: E402
from spendguard.interface.capability_surface_generation import capture_capability_tool_call  # noqa: E402
from spendguard.store.call_corpus import callio, batch_result_interpretation  # noqa: E402


def resource_surface_setup(stack, root, stage):
    """Install an offline batch and inject one failure at the specified boundary."""
    output, request = root / "output", root / "request"
    identifiers = _IDENTIFIERS if stage in ("gap", "gap_write") else (_IDENTIFIER,)
    output.write_text("".join(json.dumps(fixtures.EmbedBatchContractTests.vendor_row(cid, (0, 1))) + "\n"
                              for cid in identifiers))
    request.write_text("".join(json.dumps(fixtures.EmbedBatchContractTests.request_row(cid, ["a", "b"])) + "\n"
                               for cid in identifiers))
    client = fixtures.EmbedBatchClient(output)
    client.batch.input_file_id = "request"
    client.batch.error_file_id = None
    client.files.with_streaming_response.content = lambda name: fixtures.EmbedStreamingResponse(
        request if name == "request" else output, client.counter)
    stack.enter_context(patch.object(callio, "_oai_client", return_value=client))
    if stage == "readback":
        stack.enter_context(patch.object(embed_batch_verdict, "_prepare_one_embed_row", side_effect=MemoryError("test")))
    elif stage == "emission":
        stack.enter_context(patch.object(embed_batch_collection, "_decode_embed_emission_group",
                                       side_effect=MemoryError("test")))
    elif stage == "serialization":
        original = batch_result_interpretation._serialize_embed_record
        def fail_embed_record(record):
            if record[0] == _IDENTIFIER and record[2].get("index") == 1:
                raise MemoryError("test")
            return original(record)
        stack.enter_context(patch.object(batch_result_interpretation, "_serialize_embed_record",
                                       side_effect=fail_embed_record))
    elif stage in ("gap", "gap_write"):
        original = batch_result_interpretation._serialize_embed_record
        target = os.environ[_TARGET]
        failure = next(kind for kind in _FAILURES if kind.__name__ == os.environ[_FAILURE])
        def fail_embed_gap_record(record):
            if record[0] == target and record[2].get("index") == 1:
                raise MemoryError("first-level failure")
            if (stage == "gap" and record[0] == target
                    and record[2].get("error") == "EMBED_SERIALIZATION_RESOURCE_FAILURE"):
                raise failure("gap failure")
            return original(record)
        stack.enter_context(patch.object(batch_result_interpretation, "_serialize_embed_record",
                                       side_effect=fail_embed_gap_record))
        if stage == "gap_write":
            from spendguard.platform import distribution_user_site
            original_fdopen = os.fdopen
            class PartialGapWrite:
                def __init__(self, wrapped):
                    self.wrapped = wrapped
                def __enter__(self):
                    self.wrapped.__enter__()
                    return self
                def __exit__(self, *args):
                    return self.wrapped.__exit__(*args)
                def __getattr__(self, name):
                    return getattr(self.wrapped, name)
                def write(self, payload):
                    record = json.loads(payload)
                    if (record["custom_id"] == target
                            and record["info"].get("error") == "EMBED_SERIALIZATION_RESOURCE_FAILURE"):
                        self.wrapped.write(payload[:1])
                        raise failure("partial gap write")
                    return self.wrapped.write(payload)
            def wrap_gap_stage(descriptor, mode, *args, **kwargs):
                wrapped = original_fdopen(descriptor, mode, *args, **kwargs)
                return PartialGapWrite(wrapped) if mode == "wb" and kwargs.get("buffering") == 0 else wrapped
            stack.enter_context(patch.object(distribution_user_site.os, "fdopen", side_effect=wrap_gap_stage))
    else:
        raise ValueError(stage)


def invoke_resource_surface_cli():
    destination = Path(os.environ[_DESTINATION])
    with ExitStack() as stack:
        resource_surface_setup(stack, destination.parent, os.environ[_STAGE])
        sys.argv = [str(Path(sys.executable).parent / "spendguard"), "collect-embed-batch", "--batch-id", _BATCH,
                    "--intent", _INTENT, "--output-path", str(destination)]
        runpy.run_path(sys.argv[0], run_name="__main__")


class EmbedBatchResourceSurfaceTests(unittest.TestCase):
    def test_duplicate_anomaly_precedes_later_row_resource_gap(self):
        original = embed_batch_verdict._prepare_one_embed_row
        calls = []
        def fail_second_duplicate_row(*args):
            if calls:
                raise MemoryError("later duplicate row")
            calls.append(args[1])
            return original(*args)
        row = fixtures.EmbedBatchContractTests.vendor_row(_IDENTIFIER)
        request = fixtures.EmbedBatchContractTests.request_row(_IDENTIFIER)
        with patch.object(embed_batch_verdict, "_prepare_one_embed_row", side_effect=fail_second_duplicate_row):
            verdict, rows = fixtures.EmbedBatchContractTests().collect_case([row, row], [request])
        self.assertEqual(verdict["state"], "INCOMPLETE")
        self.assertIn({"code": "ANOMALIES", "count": 1}, verdict["reasons"])
        self.assertIn({"code": "EMBED_ROW_RESOURCE_FAILURE", "count": 1}, verdict["reasons"])
        self.assertEqual(verdict["counts"]["anomalies"], 1)
        self.assertEqual(verdict["counts"]["embed_row_resource_failure"], 1)
        self.assertEqual(len(rows), 2)
        self.assertEqual([row[0] for row in rows], [_IDENTIFIER, _IDENTIFIER])
        self.assertEqual(rows[1][2]["error"], "EMBED_ROW_RESOURCE_FAILURE")
        self.assertEqual(rows[0][2]["error"], "DUPLICATE_OUTPUT_ID")

    def test_unserializable_gap_is_counted_across_surfaces_and_positions(self):
        code = "EMBED_GAP_RECORD_FAILURE"
        for target in _IDENTIFIERS:
            for failure in _FAILURES:
                for surface in ("api", "cli", "mcp"):
                    with self.subTest(target=target, failure=failure.__name__, surface=surface), \
                            tempfile.TemporaryDirectory(prefix="spendguard-agent-gap-surface-") as directory:
                        root = Path(directory)
                        destination = root / "vectors.jsonl"
                        settings = {_TARGET: target, _FAILURE: failure.__name__}
                        if surface == "cli":
                            env = dict(os.environ, **settings, **{_CHILD: "cli", _STAGE: "gap",
                                                                _DESTINATION: str(destination)})
                            process = subprocess.run([sys.executable, str(Path(__file__).resolve())], env=env,
                                                     capture_output=True, text=True, check=False)
                            self.assertEqual(process.returncode, 1, process.stderr)
                            result = json.loads(process.stdout)["result"]
                        else:
                            with patch.dict(os.environ, settings), ExitStack() as stack:
                                resource_surface_setup(stack, root, "gap")
                                if surface == "api":
                                    result = write_embed_batch_jsonl(_BATCH, destination, intent=_INTENT)
                                else:
                                    _, variant = registered_callable_cli_commands()["collect-embed-batch"]
                                    result = capture_capability_tool_call(variant, {
                                        "batch_id": _BATCH, "intent": _INTENT,
                                        "output_path": str(destination)})["result"]
                        self.assertEqual(result["state"], "INCOMPLETE")
                        for reason in (code, "EMBED_SERIALIZATION_RESOURCE_FAILURE"):
                            self.assertIn({"code": reason, "count": 1}, result["reasons"])
                            self.assertEqual(result["counts"][reason.lower()], 1)
                        records = [json.loads(line) for line in Path(result["output_path"]).read_text().splitlines()]
                        self.assertEqual({row["custom_id"] for row in records}, set(_IDENTIFIERS) - {target})
                        self.assertEqual(len(records), 2 * (len(_IDENTIFIERS) - 1))

    def test_partial_gap_write_is_counted_across_surfaces_and_positions(self):
        for target in _IDENTIFIERS:
            for failure in _FAILURES:
                for surface in ("api", "cli", "mcp"):
                    with self.subTest(target=target, failure=failure.__name__, surface=surface), \
                            tempfile.TemporaryDirectory(prefix="spendguard-agent-gap-write-") as directory:
                        root = Path(directory)
                        destination = root / "vectors.jsonl"
                        settings = {_TARGET: target, _FAILURE: failure.__name__}
                        if surface == "cli":
                            env = dict(os.environ, **settings, **{_CHILD: "cli", _STAGE: "gap_write",
                                                                _DESTINATION: str(destination)})
                            process = subprocess.run([sys.executable, str(Path(__file__).resolve())], env=env,
                                                     capture_output=True, text=True, check=False)
                            self.assertEqual(process.returncode, 1, process.stderr)
                            result = json.loads(process.stdout)["result"]
                        else:
                            with patch.dict(os.environ, settings), ExitStack() as stack:
                                resource_surface_setup(stack, root, "gap_write")
                                if surface == "api":
                                    result = write_embed_batch_jsonl(_BATCH, destination, intent=_INTENT)
                                else:
                                    _, variant = registered_callable_cli_commands()["collect-embed-batch"]
                                    result = capture_capability_tool_call(variant, {
                                        "batch_id": _BATCH, "intent": _INTENT,
                                        "output_path": str(destination)})["result"]
                        self.assertEqual(result["state"], "INCOMPLETE")
                        for reason in ("EMBED_GAP_RECORD_FAILURE", "EMBED_SERIALIZATION_RESOURCE_FAILURE"):
                            self.assertIn({"code": reason, "count": 1}, result["reasons"])
                            self.assertEqual(result["counts"][reason.lower()], 1)
                        records = [json.loads(line) for line in Path(result["output_path"]).read_text().splitlines()]
                        self.assertEqual({row["custom_id"] for row in records}, set(_IDENTIFIERS) - {target})
                        self.assertEqual(len(records), 2 * (len(_IDENTIFIERS) - 1))

    def test_resource_failure_propagates_on_each_surface(self):
        for stage, code in _STAGES.items():
            expected_verdict = None
            for surface in ("api", "cli", "mcp"):
                with self.subTest(stage=stage, surface=surface), tempfile.TemporaryDirectory(
                        prefix="spendguard-agent-resource-surface-case-") as directory:
                    root = Path(directory)
                    destination = root / "vectors.jsonl"
                    if surface == "cli":
                        env = dict(os.environ, **{_CHILD: "cli", _STAGE: stage, _DESTINATION: str(destination)})
                        process = subprocess.run([sys.executable, str(Path(__file__).resolve())], env=env,
                                                 capture_output=True, text=True, check=False)
                        self.assertEqual(process.returncode, 1, process.stderr)
                        result = json.loads(process.stdout)["result"]
                    else:
                        with ExitStack() as stack:
                            resource_surface_setup(stack, root, stage)
                            if surface == "api":
                                result = write_embed_batch_jsonl(_BATCH, destination, intent=_INTENT)
                            else:
                                _, variant = registered_callable_cli_commands()["collect-embed-batch"]
                                result = capture_capability_tool_call(variant, {
                                    "batch_id": _BATCH, "intent": _INTENT, "output_path": str(destination)})["result"]
                    self.assertEqual(result.get("state"), "INCOMPLETE", result)
                    self.assertIn({"code": code, "count": 1}, result["reasons"])
                    self.assertEqual(result["counts"][code.lower()], 1)
                    verdict = {key: result[key] for key in ("state", "reasons", "counts")}
                    if expected_verdict is None:
                        expected_verdict = verdict
                    else:
                        self.assertEqual(verdict, expected_verdict)
                    published = destination.with_name(destination.name + ".partial-INCOMPLETE")
                    self.assertEqual(Path(result["output_path"]), published)
                    records = [json.loads(line) for line in published.read_text().splitlines()]
                    self.assertEqual(len(records), 1)
                    self.assertEqual(records[0]["custom_id"], _IDENTIFIER)
                    self.assertIsNone(records[0]["vector"])
                    self.assertEqual(records[0]["info"]["error"], code)


if __name__ == "__main__":
    if os.environ[_CHILD] == "cli":
        invoke_resource_surface_cli()
    else:
        unittest.main(verbosity=2)
