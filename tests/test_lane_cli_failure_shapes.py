"""Structured lane CLI failures distinguish input, fan, and task outcomes."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-cli-failure-shapes-")
import contextlib
import io
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp())
from spendguard import lane_balance  # noqa: E402
from spendguard.platform import lanes  # noqa: E402


def run_lane_failure_case(args):
    output, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        code = lanes.main(args)
    return code, [json.loads(line) for line in output.getvalue().splitlines()]


code, records = run_lane_failure_case(["--bulk", "--jsonl"])
assert code != 0 and records[0]["reason_class"] == "input_error"

with tempfile.TemporaryDirectory() as directory:
    task_path = Path(directory) / "tasks"
    task_path.write_text('"task"\n')
    args = ["--bulk", "intent", "--jsonl", "--file", str(task_path)]
    code, records = run_lane_failure_case(args + ["--schema-file", str(task_path / "absent")])
    assert code != 0 and records[0]["reason_class"] == "input_error"
    task_path.write_text('"task"\nbad json\n')
    code, records = run_lane_failure_case(args)
    assert code != 0 and records[0]["reason_class"] == "input_error"
    task_path.write_text('"task"\n')
    task_row = {"text": None, "error": "failed", "lane": "lane"}
    with patch.object(lane_balance, "bulk_delegate", return_value=[task_row]):
        code, records = run_lane_failure_case(args)
    assert code != 0 and records[0]["type"] == "refusal" and records[0]["message"] == "failed"
    fan_row = {**task_row, "fan_refused": True, "refusal_class": "lane_unavailable"}
    with patch.object(lane_balance, "bulk_delegate", return_value=[fan_row]):
        code, records = run_lane_failure_case(args)
    assert code != 0 and records[0]["reason_class"] == "lane_unavailable"
print("lane CLI failure shapes: PASS")
