"""Offline regressions for lane fan refusals and zero-spend gate estimates."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-cli-refusal-estimate-regression-")
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="sg-cli-refusal-"))

from spendguard import adapters, dispatch, lane_economics, lane_quota_cost  # noqa: E402
from spendguard.manage.admission.gate import (  # noqa: E402
    BILLED_CALL_REFUSED, LANE_REFUSAL_EXIT_CODES, LANE_UNAVAILABLE,
    QUOTA_ADMISSION_REFUSED, QUOTA_EXHAUSTED,
)
from spendguard.manage.admission.spend_refusal_error import MeteredCallRefused  # noqa: E402
from spendguard.manage.routing import lane_balance  # noqa: E402
from spendguard.platform import lanes  # noqa: E402


def invoke_refusal_estimate_cli(arguments):
    output, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        code = lanes.main(arguments)
    return code, output.getvalue(), errors.getvalue()


def check_cli_refusal_rows():
    with tempfile.TemporaryDirectory() as directory:
        task_path, out_path = Path(directory) / "tasks", Path(directory) / "out"
        task_path.write_text('"first"\n"second"\n')
        args = ["--bulk", "intent", "--jsonl", "--file", str(task_path), "--out", str(out_path)]
        for reason in (BILLED_CALL_REFUSED, LANE_UNAVAILABLE, QUOTA_ADMISSION_REFUSED, QUOTA_EXHAUSTED):
            rows = [{"text": "completed", "lane": "lane", "error": None},
                    {"text": None, "lane": "lane", "error": "refused", "refusal_class": reason}]
            with patch.object(lane_balance, "bulk_delegate", return_value=rows):
                code, output, errors = invoke_refusal_estimate_cli(args)
            assert code == LANE_REFUSAL_EXIT_CODES[reason], (reason, code, output, errors)
            assert json.loads(output)["reason_class"] == reason
            assert json.loads(output)["completed_rows"] == 1
            partial = Path(json.loads(output)["partial_results_path"])
            assert [json.loads(line)["text"] for line in partial.read_text().splitlines()] == ["completed"]
            assert not out_path.exists()

        checkpoint = Path(directory) / "checkpoint"
        args += ["--refuse-billed", "--checkpoint", str(checkpoint)]
        calls = []

        def offline_refusing_lane(model, prompt, **kwargs):
            calls.append(prompt)
            if prompt == "second":
                raise MeteredCallRefused("metered fallback refused")
            return {"text": "completed", "cost": 0}

        with (patch.object(lane_balance, "_bulk_arms", return_value=[("codex", "model")]),
              patch.object(adapters, "call", side_effect=offline_refusing_lane),
              patch.object(dispatch, "acquire_or_none", return_value=0),
              patch.object(dispatch, "release")):
            code, output, errors = invoke_refusal_estimate_cli(args)
            assert code == LANE_REFUSAL_EXIT_CODES[BILLED_CALL_REFUSED], (code, output, errors)
            assert json.loads(output)["reason_class"] == BILLED_CALL_REFUSED
            assert json.loads(Path(json.loads(output)["partial_results_path"]).read_text().splitlines()[0])["text"] == "completed"
            assert any(json.loads(line)["r"].get("text") == "completed" for line in checkpoint.read_text().splitlines())
            calls.clear()
            code, output, errors = invoke_refusal_estimate_cli(args)
            assert code == LANE_REFUSAL_EXIT_CODES[BILLED_CALL_REFUSED] and "first" not in calls



def check_timeout_partial_results_preserve_completed_rows():
    with tempfile.TemporaryDirectory() as directory:
        task_path, out_path = Path(directory) / "tasks", Path(directory) / "out"
        tasks = ["first", "stalled", "third"]
        task_path.write_text("".join(json.dumps(task) + "\n" for task in tasks))
        completed = [{"text": "first result", "lane": "first lane", "error": None},
                     {"text": "third result", "lane": "second lane", "error": None}]
        timed_out = {"text": None, "reason": "fan_coordinator_timeout", "error": "timeout"}
        rows = [completed[0], timed_out, completed[1]]
        args = ["--bulk", "intent", "--jsonl", "--file", str(task_path), "--out", str(out_path)]
        with patch.object(lane_balance, "bulk_delegate", return_value=rows):
            code, output, errors = invoke_refusal_estimate_cli(args)
        record = json.loads(output)
        assert code != 0, (code, output, errors)
        assert record["completed_rows"] == len(completed)
        saved = [json.loads(line) for line in Path(record["partial_results_path"]).read_text().splitlines()]
        assert saved == [{"i": 0, "task": tasks[0], **completed[0]},
                         {"i": 2, "task": tasks[2], **completed[1]}]
        assert not out_path.exists()


def check_refused_fan_preserves_existing_output():
    with tempfile.TemporaryDirectory() as directory:
        task_path, out_path = Path(directory) / "tasks", Path(directory) / "out"
        task_path.write_text('"first"\n"second"\n')
        original = b"existing output\n"
        out_path.write_bytes(original)
        sibling = out_path.with_name(out_path.name + lanes._PARTIAL_RESULTS_SUFFIX)
        sibling.write_bytes(original)
        args = ["--bulk", "intent", "--jsonl", "--file", str(task_path), "--out", str(out_path)]
        refused = {"text": None, "fan_refused": True, "refusal_class": LANE_UNAVAILABLE}
        before = set(out_path.parent.iterdir())
        with patch.object(lane_balance, "bulk_delegate", return_value=[refused, refused]):
            code, output, _ = invoke_refusal_estimate_cli(args)
        assert code == LANE_REFUSAL_EXIT_CODES[LANE_UNAVAILABLE]
        assert json.loads(output)["completed_rows"] == 0
        assert json.loads(output)["partial_results_path"] is None
        assert set(out_path.parent.iterdir()) == before
        assert out_path.read_bytes() == original and sibling.read_bytes() == original

        completed = {"text": "completed", "lane": "lane", "error": None}
        with patch.object(lane_balance, "bulk_delegate", return_value=[completed, refused]):
            code, output, errors = invoke_refusal_estimate_cli(args)
        record = json.loads(output)
        assert code != 0 and out_path.read_bytes() == original and sibling.read_bytes() == original
        partial = Path(record["partial_results_path"])
        assert partial.parent == out_path.parent and str(partial) in errors
        assert [json.loads(line)["text"] for line in partial.read_text().splitlines()] == ["completed"]

        with patch.object(lane_balance, "bulk_delegate", return_value=[completed, {"error": "failed"}]):
            code, output, _ = invoke_refusal_estimate_cli(args)
        assert code != 0 and out_path.read_bytes() == original
        assert json.loads(output)["partial_results_path"] != str(partial)
        assert sibling.read_bytes() == original

        with patch.object(lane_balance, "bulk_delegate", return_value=[completed, completed]):
            code, _, _ = invoke_refusal_estimate_cli(args)
        assert code == 0 and len(out_path.read_text().splitlines()) == 2
        assert sibling.read_bytes() == original and partial.exists()
        out_path.write_bytes(original)

        with (patch.object(lane_balance, "bulk_delegate", return_value=[completed, completed]),
              patch.object(lanes.os, "replace", side_effect=OSError("rename failed"))):
            code, _, errors = invoke_refusal_estimate_cli(args)
        assert code != 0 and "rename failed" in errors
        assert out_path.read_bytes() == original


def check_fan_partial_write_failure_preserves_refusal():
    with tempfile.TemporaryDirectory() as directory:
        task_path = Path(directory) / "tasks"
        task_path.write_text('"first"\n"second"\n')
        unwritable = Path(directory) / "unwritable"
        unwritable.mkdir()
        writable_mode = unwritable.stat().st_mode
        unwritable.chmod(stat.S_IRUSR | stat.S_IXUSR)
        out_path = unwritable / "out"
        args = ["--bulk", "intent", "--jsonl", "--file", str(task_path), "--out", str(out_path)]
        completed = {"text": "completed", "lane": "lane", "error": None}
        refused = {"text": None, "fan_refused": True, "refusal_class": LANE_UNAVAILABLE}
        with patch.object(lane_balance, "bulk_delegate", return_value=[completed, refused]):
            baseline_code, baseline_output, _ = invoke_refusal_estimate_cli(args[:-2])
        try:
            with patch.object(lane_balance, "bulk_delegate", return_value=[completed, refused]):
                code, output, errors = invoke_refusal_estimate_cli(args)
        finally:
            unwritable.chmod(writable_mode)
        record = json.loads(output)
        assert code == LANE_REFUSAL_EXIT_CODES[LANE_UNAVAILABLE], (code, record, errors)
        assert record["reason_class"] == LANE_UNAVAILABLE
        assert baseline_code == code
        assert record["completed_rows"] == 1
        assert {key: value for key, value in record.items() if key != "partial_results_write_error"} == json.loads(baseline_output)
        assert record["partial_results_write_error"] and record["partial_results_write_error"] in errors
        assert record["partial_results_path"] is None


def check_cli_gate_estimate_no_calls():
    with tempfile.TemporaryDirectory() as directory:
        task_path = Path(directory) / "tasks"
        task_path.write_text('"task"\n')
        args = ["--bulk", "intent", "--jsonl", "--file", str(task_path), "--gate", "--estimate",
                "--quality-bar", "answer correctly", "--refuse-billed"]
        with (patch.object(lane_balance, "bulk_delegate", side_effect=AssertionError("fan called")),
              patch.object(lane_balance, "lane_bulk_gate_workflow", side_effect=AssertionError("gate called")),
              patch.object(adapters, "call", side_effect=AssertionError("adapter called")),
              patch.object(lane_balance, "_bulk_arms", return_value=[("test-lane", "test-model")]),
              patch.object(lane_economics, "prompt_lane_reserved", return_value=False),
              patch.object(lane_quota_cost, "quota_preflight", return_value=[]),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_eval_model", return_value="test-judge")):
            code, output, errors = invoke_refusal_estimate_cli(args)
        assert code == 0, (code, output, errors)
        plan = json.loads(output)
        assert plan["sampled_task_indexes"] == [0]
        assert plan["sample_size"] == 1 and plan["lanes"] and plan["eval_model"]
        assert "metered_most_expensive_arm_estimate_usd" in plan and "estimated_lane_plan_value_usd" in plan
        assert "does not bind individual task contents" in plan["signature_scope"]
        assert "gate.freshness_hours" in plan["signature_scope"]


if __name__ == "__main__":
    cases = {"refusal": check_cli_refusal_rows, "estimate": check_cli_gate_estimate_no_calls,
             "preserve": check_refused_fan_preserves_existing_output,
             "write_failure": check_fan_partial_write_failure_preserves_refusal,
             "timeout_partial": check_timeout_partial_results_preserve_completed_rows}
    for case in ([cases[sys.argv[1]]] if len(sys.argv) > 1 else cases.values()):
        case()
    print("lane CLI regression: PASS")
