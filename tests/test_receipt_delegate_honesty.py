"""Regression coverage for honest risk and delegation receipt rendering."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-delegate-honesty-")
import contextlib
import io
from unittest.mock import patch

from spendguard import delegate_router
from spendguard.analyze.spend_reporting import receipt_render
from spendguard.manage.admission import admission_accessors


def test_receipt_unknown_risk_has_no_none_percentage():
    risk = {"lane": "fixture-lane", "at_risk": True, "remaining_pct": None}
    with patch.object(admission_accessors, "resolve_risks", return_value=[risk]):
        output = "\n".join(receipt_render._tally_lines({}))
    assert "fixture-lane remaining unknown" in output
    assert "None%" not in output


def test_delegate_handoff_preserves_computed_classification():
    classification = {"kind": "agentic", "provider": "codex", "why": "cached classification"}
    output = io.StringIO()
    with contextlib.redirect_stderr(output), \
            patch.object(delegate_router, "_delegate_release_state_warning", return_value=None), \
            patch.object(delegate_router, "classify_task", return_value=classification), \
            patch.object(delegate_router, "start_delegate_job", return_value={"state": "running", "job_id": "fixture"}), \
            patch.object(delegate_router, "wait_for_delegate_job_handoff", return_value={"status": "running", "job_id": "fixture"}), \
            patch("spendguard.fleet.register_consumer"):
        delegate_router.delegate_cli(["fixture task", "--yes"])
    assert "classification: agentic → codex — cached classification" in output.getvalue()


def test_cold_delegate_receipt_identifies_actual_transport():
    execution = {"text": "done", "execution_started": True, "turn_completion": "completed",
                 "transport": "codex-exec-mcp"}
    estimate = {"plan": "codex", "model": "fixture", "input_tokens": 1, "output_tokens": 1}
    classification = {"kind": "agentic", "why": "fixture"}
    with patch.object(delegate_router.lane_registry, "lane_spec", return_value={"exec": "codex_exec", "provider": "codex"}), \
            patch.object(delegate_router.pricing, "realtime_cost", return_value=0), \
            patch.object(delegate_router, "_measured_claude_overage_ratio", return_value=None), \
            patch.object(delegate_router.guard, "record_decision"), \
            patch.object(delegate_router.guard, "record_saving"), \
            patch.object(delegate_router, "_schedule_terminal_delegate_workspace_reclaim"):
        result = delegate_router._assemble_delegate_execution_result(execution, result={}, classification=classification,
                    estimate=estimate, intent="fixture", changed_files=[])
    assert "cold execution" in result["receipt"]["est_value_basis"]


if __name__ == "__main__":
    test_receipt_unknown_risk_has_no_none_percentage()
    test_delegate_handoff_preserves_computed_classification()
    test_cold_delegate_receipt_identifies_actual_transport()
    print("receipt and delegate honesty: 3 passed")
