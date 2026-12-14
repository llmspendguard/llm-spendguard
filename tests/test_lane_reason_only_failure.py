"""A producer can return a failure whose exception message is empty."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-reason-only-failure-")
import contextlib
import io
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

assert os.environ.get("SPENDGUARD_HOME")
from spendguard import adapters, dispatch  # noqa: E402
from spendguard.manage.routing import lane_balance  # noqa: E402
from spendguard.platform import lanes  # noqa: E402


def verify_reason_only_lane_failure():
    with tempfile.TemporaryDirectory() as directory:
        task_path, out_path = Path(directory) / "tasks", Path(directory) / "out"
        task_path.write_text('"task"\n')
        original = b"existing output"
        out_path.write_bytes(original)
        output, errors = io.StringIO(), io.StringIO()
        args = ["--bulk", "intent", "--jsonl", "--file", str(task_path), "--out", str(out_path)]
        with (patch.object(lane_balance, "_bulk_arms", return_value=[("codex", "model")]),
              patch.object(adapters, "call", side_effect=ValueError()),
              patch.object(dispatch, "acquire_or_none", return_value=0),
              patch.object(dispatch, "release"),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors)):
            code = lanes.main(args)
        assert code != 0, (code, output.getvalue(), errors.getvalue())
        assert json.loads(output.getvalue())["message"] == "call_raised"
        assert out_path.read_bytes() == original


verify_reason_only_lane_failure()
print("lane reason-only failure: PASS")
