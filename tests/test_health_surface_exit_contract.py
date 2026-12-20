"""Health surfaces return the outcome of their observed causes."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-health-surface-exit-")

import contextlib
import io
import json
from unittest.mock import patch

from spendguard import cli, reliability
from spendguard.manage.admission import gate
from spendguard.platform import lanes


def test_doctor_eval_failure_exit_matches_label():
    cause = {"kind": "failure", "source": "eval judge", "reason": "fixture failure"}
    with patch.object(gate, "_report_doctor_eval_judge_policy", return_value=cause), contextlib.redirect_stdout(io.StringIO()) as output:
        status = gate.control_gate_runtime("doctor")
    assert "readiness : FAILED" in output.getvalue()
    assert status == reliability.derive_health_outcome([cause])["exit_code"]


def test_lane_probe_exit_matches_causes():
    failure = {"kind": "failure", "source": "fixture", "reason": "failed"}
    deadline = {"kind": "unreviewed", "source": "fixture", "reason": "deadline"}
    for causes in ([deadline], [failure, deadline]):
        rows = [{"lane": str(index), "ok": False, "error": cause["reason"], "causes": [cause]} for index, cause in enumerate(causes)]
        with patch.object(lanes, "probe", return_value=rows), patch.object(lanes, "lane_summary_lines", return_value=[]), contextlib.redirect_stdout(io.StringIO()):
            status = lanes.main(["--probe"])
        assert status == reliability.derive_health_outcome(causes)["exit_code"]


def test_lane_probe_display_matches_each_row_outcome():
    gap = {"kind": "unreviewed", "source": "fixture", "reason": "deadline"}
    rows = [{"lane": "pending", "ok": False, "error": "deadline", "causes": [gap]},
            {"lane": "answered", "ok": True, "latency": 0.1, "causes": [gap]}]
    output = io.StringIO()
    with patch.object(lanes, "probe", return_value=rows), patch.object(lanes, "lane_summary_lines", return_value=[]), contextlib.redirect_stdout(output):
        lanes.main(["--probe"])
    for row in rows:
        line = next(line for line in output.getvalue().splitlines() if row["lane"] in line)
        assert reliability.derive_health_outcome(row["causes"])["label"] in line


def test_cli_health_exception_emits_json():
    from spendguard import mcp_server
    output = io.StringIO()
    with patch.object(mcp_server, "_tool_health", side_effect=RuntimeError("fixture error")), contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
        status = cli.cli_health_command(["--json"])
    result = json.loads(output.getvalue())
    assert result["exit_code"] == status
    assert any(cause["kind"] == "unreviewed" and "fixture error" in cause["reason"] for cause in result["causes"])


def test_doctor_catalog_gap_uses_outcome():
    from spendguard.store import reference_data
    cause = {"kind": "unreviewed", "source": "doctor", "reason": "fixture catalog gap"}
    output = io.StringIO()
    with patch.object(reference_data, "catalog_read_only_inspection", side_effect=reference_data.CatalogRecoveryNeeded(cause["reason"])), contextlib.redirect_stdout(output):
        status = cli._dispatch(["doctor"])
    expected = reliability.derive_health_outcome([cause])
    assert expected["label"] in output.getvalue()
    assert status == expected["exit_code"]


if __name__ == "__main__":
    test_doctor_eval_failure_exit_matches_label()
    test_lane_probe_exit_matches_causes()
    test_lane_probe_display_matches_each_row_outcome()
    test_cli_health_exception_emits_json()
    test_doctor_catalog_gap_uses_outcome()
