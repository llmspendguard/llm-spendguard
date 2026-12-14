"""Offline regression proofs for receipt visibility."""
from unittest.mock import patch

from spendguard.analyze.spend_reporting import receipt_render
from spendguard import lane_queue

PROJECT_LIMIT = 6


def test_receipt_project_omission_count():
    projects = {f"project-{number}": number + 1 for number in range(PROJECT_LIMIT + 2)}
    tree = {"org": {"month": 1, "teams": {"team": {"month": 1, "projects": projects}}}}
    with patch.object(receipt_render, "tally", return_value={}), \
         patch.object(receipt_render, "_two_axis_table", return_value=[]), \
         patch.object(receipt_render, "_saved_lines", return_value=[]), \
         patch.object(receipt_render, "_est_tree", return_value=tree), \
         patch("spendguard.manage.admission.intent_family_budget_lines", return_value=[]):
        output = receipt_render.render_tree()
    assert "2 projects omitted" in output


def test_receipt_queue_failure_not_drainable():
    with patch.object(lane_queue, "queue_depth", return_value={"failed": 4}), \
         patch.object(lane_queue, "queue_gate_blocked_summary", return_value=[]), \
         patch.object(lane_queue, "read_overload_skip", return_value=None), \
         patch.object(receipt_render, "_lane_activity", return_value={}), \
         patch.object(receipt_render, "_routed_lane_value", return_value={}), \
         patch.object(receipt_render, "_est_by_source", return_value={}), \
         patch.object(receipt_render, "_basis_line", return_value=[]), \
         patch.object(receipt_render, "_unpriced_lines", return_value=[]), \
         patch.object(receipt_render, "_truncated_lines", return_value=[]), \
         patch.object(receipt_render, "_quarantine_lines", return_value=[]):
        output = "\n".join(receipt_render._two_axis_table({}))
    assert "failed" in output and "spendguard lanes --queue" in output
    assert "drain onto idle lanes" not in output


def test_receipt_queue_advice_by_state():
    cases = [
        ({"failed": 4}, [], False, True, False),
        ({"pending": 3}, [{"intent": "fixture", "count": 3, "pending": 3,
                            "oldest_ts": "2020-01-01T00:00:00+00:00"}], False, False, True),
        ({"pending": 2}, [], True, False, False),
        ({"pending": 4, "failed": 1}, [{"intent": "fixture", "count": 3, "pending": 3,
                                        "oldest_ts": "2020-01-01T00:00:00+00:00"}], True, True, True),
    ]
    for depth, blocked, drains, failed, gated in cases:
        with patch.object(lane_queue, "queue_depth", return_value=depth), \
             patch.object(lane_queue, "queue_gate_blocked_summary", return_value=blocked), \
             patch.object(lane_queue, "read_overload_skip", return_value=None), \
             patch.object(receipt_render, "_lane_activity", return_value={}), \
             patch.object(receipt_render, "_routed_lane_value", return_value={}), \
             patch.object(receipt_render, "_est_by_source", return_value={}), \
             patch.object(receipt_render, "_basis_line", return_value=[]), \
             patch.object(receipt_render, "_unpriced_lines", return_value=[]), \
             patch.object(receipt_render, "_truncated_lines", return_value=[]), \
             patch.object(receipt_render, "_quarantine_lines", return_value=[]):
            output = "\n".join(receipt_render._two_axis_table({}))
        assert ("drain onto idle lanes" in output) == drains
        assert ("spendguard lanes --queue" in output) == failed
        assert ("gated_batch" in output) == gated


def test_receipt_gate_timeout_exposes_unknown_count():
    failures = []
    with patch.object(lane_queue, "queue_depth", return_value={"pending": 1}), \
         patch.object(lane_queue, "queue_gate_blocked_summary", side_effect=TimeoutError("budget")):
        output = "\n".join(lane_queue._queue_receipt_visibility_lines(failures))
    assert "gate diagnostics unavailable" in output and "count unknown" in output
    assert "drain onto idle lanes" not in output and failures


if __name__ == "__main__":
    test_receipt_project_omission_count()
    test_receipt_queue_failure_not_drainable()
    test_receipt_queue_advice_by_state()
    test_receipt_gate_timeout_exposes_unknown_count()
    print("receipt visibility stage 1: 4 passed")
