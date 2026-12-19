"""The checked-in shard timings remain recent and cover the current scripts."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-gate-timing-currency-")

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import _gate_shard_plan as gate_timing_plan

GATE_CURRENCY_ROOT = Path(__file__).resolve().parent.parent
GATE_CURRENCY_NOW = datetime.now(timezone.utc)
GATE_CURRENCY_SAMPLE_NODEID = "tests/test_runner.py::test_script[sample.py]"


def test_gate_timing_manifest_is_current():
    manifest = gate_timing_plan.read_gate_shard_manifest(GATE_CURRENCY_ROOT / gate_timing_plan.GATE_SHARD_MANIFEST_FILENAME)
    scripts = (path.name for path in (GATE_CURRENCY_ROOT / "tests").glob("test_*.py") if path.name != "test_runner.py")
    gate_timing_plan.verify_gate_timing_currency(manifest, scripts, GATE_CURRENCY_NOW)
    assert gate_timing_plan.gate_shard_effective_count(manifest) <= gate_timing_plan.GATE_SHARD_MATRIX_LIMIT


def test_gate_shard_matrix_limit_refuses_oversized_plan():
    limit = gate_timing_plan.GATE_SHARD_MATRIX_LIMIT
    manifest = {"schema_version": gate_timing_plan.GATE_SHARD_SCHEMA_VERSION, "shard_count": 1,
                "durations": {f"case-{index}": gate_timing_plan.GATE_SHARD_TARGET_SECONDS
                              for index in range(limit + 1)}}
    with pytest.raises(gate_timing_plan.GateShardEvidenceError, match="matrix limit"):
        gate_timing_plan.gate_shard_workflow_matrix(manifest)


def test_gate_timing_guard_rejects_stale_and_missing_evidence():
    manifest = {"schema_version": gate_timing_plan.GATE_SHARD_SCHEMA_VERSION, "shard_count": 1,
                "durations": {GATE_CURRENCY_SAMPLE_NODEID: 1}, "updated_at": GATE_CURRENCY_NOW.isoformat()}
    gate_timing_plan.verify_gate_timing_currency(manifest, ["sample.py"], GATE_CURRENCY_NOW)
    stale = dict(manifest, updated_at=(GATE_CURRENCY_NOW - gate_timing_plan.GATE_SHARD_MAX_MANIFEST_AGE - timedelta(seconds=1)).isoformat())
    with pytest.raises(gate_timing_plan.GateShardEvidenceError, match="regenerate_gate_durations"):
        gate_timing_plan.verify_gate_timing_currency(stale, ["sample.py"], GATE_CURRENCY_NOW)
    missing = [f"new_{index}.py" for index in range(gate_timing_plan.GATE_SHARD_MAX_UNTIMED_FILES + 1)]
    with pytest.raises(gate_timing_plan.GateShardEvidenceError, match="regenerate_gate_durations"):
        gate_timing_plan.verify_gate_timing_currency(manifest, missing, GATE_CURRENCY_NOW)


def test_gate_shard_target_is_three_minutes():
    assert gate_timing_plan.GATE_SHARD_TARGET_SECONDS == 180
    manifest = {"schema_version": gate_timing_plan.GATE_SHARD_SCHEMA_VERSION, "shard_count": 1,
                "durations": {f"case-{index}": 100 for index in range(4)}}
    assert gate_timing_plan.gate_shard_effective_count(manifest) == 3


if __name__ == "__main__":
    test_gate_timing_manifest_is_current()
    test_gate_shard_matrix_limit_refuses_oversized_plan()
    test_gate_timing_guard_rejects_stale_and_missing_evidence()
    test_gate_shard_target_is_three_minutes()
