"""The symgrep bulk CLI shape admits unknown quota without an override."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-symgrep-unknown-quota-")

import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard import adapters, dispatch, lane_economics, lane_quota_cost
from spendguard.manage.routing import lane_balance
from spendguard.platform import lanes

SYMGREP_FAN_SIZE = 50
SYMGREP_LANES = ("zai-coding", "codex", "gemini")
SYMGREP_CAPACITY = 2
SYMGREP_INTENT = "symgrep-unknown-quota-fixture"


def test_symgrep_unknown_quota_fan_admission():
    prompts = [f"row-{index}" for index in range(SYMGREP_FAN_SIZE)]
    headroom = [{"lane": lane, "known": False, "remaining_pct": None, "buckets": []}
                for lane in SYMGREP_LANES]
    with TemporaryDirectory(prefix="sg-symgrep-fan-") as directory:
        root = Path(directory)
        input_path, output_path = root / "input", root / "output"
        input_path.write_text("".join(json.dumps(prompt) + "\n" for prompt in prompts))
        arguments = ["--bulk", SYMGREP_INTENT, "--jsonl", "--file", str(input_path),
                     "--out", str(output_path), "--lanes", ",".join(SYMGREP_LANES),
                     "--tier", "cheap", "--refuse-billed"]
        with (patch.object(lane_balance._reference_data_accessors, "resolve_lane_model_for_tier", return_value="fixture-model"),
              patch.object(lane_balance._reference_data_accessors, "resolve_lane_provider", side_effect=lambda lane: lane),
              patch.object(lane_balance._execution_accessors, "resolve__lane_cooling", return_value=False),
              patch.object(lane_economics, "prompt_lane_reserved", return_value=False),
              patch.object(lane_economics, "economics", return_value=[]),
              patch.object(lane_economics, "measured_lane_caps", return_value=[]),
              patch.object(lane_quota_cost._platform_accessors, "resolve_lane_headroom", return_value=headroom),
              patch.object(lane_quota_cost, "measured_lane_token_cost", return_value={}),
              patch.object(lane_balance._lane_gate_accessors, "resolve_mode", return_value="off"),
              patch.object(dispatch, "lane_free", return_value=SYMGREP_CAPACITY),
              patch.object(dispatch, "acquire_or_none", return_value=0),
              patch.object(dispatch, "release"),
              patch.object(adapters, "call", side_effect=lambda model, prompt, **kwargs: {"text": prompt, "cost": 0}),
              contextlib.redirect_stdout(io.StringIO()) as stdout,
              contextlib.redirect_stderr(io.StringIO())):
            code = lanes.main(arguments)
        assert code == 0, (code, stdout.getvalue())
        rows = [json.loads(line) for line in output_path.read_text().splitlines()]
        assert [row["text"] for row in rows] == prompts


if __name__ == "__main__":
    test_symgrep_unknown_quota_fan_admission()
