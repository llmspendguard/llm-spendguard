"""Execute the published gated fan example with offline provider and judge stubs."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-documented-lane-gate-example-")
import os
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")

from spendguard import bulkgate, lane_balance  # noqa: E402


def check_documented_lane_gate_example():
    document = (Path(__file__).resolve().parents[1] / "docs" / "GATED_BULK_LANES.md").read_text()
    example = document.split("```python\n", 1)[1].split("\n```", 1)[0]
    tasks = ["sample card"]
    payload = {"results": [{"id": "sample", "label": "sample"}]}
    calls = []

    def stub_documented_fan(items, intent, **kwargs):
        calls.append((items, kwargs))
        return [{"parsed": payload, "text": "sample"} for _ in items]

    with (patch.object(lane_balance, "bulk_delegate", side_effect=stub_documented_fan),
          patch.object(bulkgate, "eval_job", return_value={"pass": True})):
        namespace = {"tasks": tasks, "estimated_fallback_usd": 0}
        exec(compile(example, "GATED_BULK_LANES.md", "exec"), namespace)
    assert len(calls) == 2 and calls[0][1]["force"]
    assert bulkgate.gate_status(namespace["sig"])["verified"]


if __name__ == "__main__":
    check_documented_lane_gate_example()
    print("documented gated fan example: PASS")
