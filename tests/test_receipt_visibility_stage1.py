"""Offline regression proofs for receipt visibility."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-visibility-stage1-")

from contextlib import contextmanager
from datetime import timedelta
import sqlite3
from unittest.mock import patch

from spendguard.analyze.spend_reporting import receipt_render, receipt_tally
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


def test_receipt_failed_queue_keeps_reference_line():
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
    assert "lane queue: 4 failed  (drain onto idle lanes: spendguard lanes --drain)" in output


def test_receipt_queue_advice_by_state():
    cases = [
        ({"failed": 4}, [], False, True, False),
        ({"pending": 3}, [{"intent": "fixture", "count": 3, "pending": 3,
                            "oldest_ts": "2020-01-01T00:00:00+00:00"}], False, False, True),
        ({"pending": 2}, [], True, False, False),
        ({"pending": 2, "parked": 1}, [{"intent": "fixture", "count": 1, "pending": 1,
                                          "parked_pending": 1, "oldest_ts": "2020-01-01T00:00:00+00:00"}], True, False, True),
        ({"pending": 1, "parked": 1}, [], False, False, False),
        ({"pending": 2, "parked": 1}, [{"intent": "fixture", "count": 1, "pending": 1,
                                          "parked_pending": 0, "oldest_ts": "2020-01-01T00:00:00+00:00"}], False, False, True),
        ({"pending": 3, "parked": 1}, [{"intent": "fixture", "count": 1, "pending": 1,
                                          "parked_pending": 0, "oldest_ts": "2020-01-01T00:00:00+00:00"}], True, False, True),
        ({"leased": 1}, [], False, False, False),
        ({"pending": 4, "failed": 1}, [{"intent": "fixture", "count": 3, "pending": 3,
                                        "oldest_ts": "2020-01-01T00:00:00+00:00"}], True, True, True),
    ]
    for depth, blocked, _drains, _failed, gated in cases:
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
        assert "drain onto idle lanes: spendguard lanes --drain)" in output
        assert ("spendguard lanes --queue" in output) is False
        assert ("gated_batch" in output) == gated


def test_receipt_gate_timeout_exposes_unknown_count():
    failures = []
    with patch.object(lane_queue, "queue_depth", return_value={"pending": 1}), \
         patch.object(lane_queue, "queue_gate_blocked_summary", side_effect=TimeoutError("budget")):
        output = "\n".join(lane_queue._queue_receipt_visibility_lines(failures))
    assert "gate diagnostics unavailable" in output and "count unknown" in output
    assert "drain onto idle lanes" in output and failures


def test_receipt_parked_ungated_rows_counted_once():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE lane_queue (intent TEXT, gate_sig TEXT, state TEXT, created_ts TEXT, defer_until TEXT)")
    now = lane_queue._utcnow()
    connection.executemany("INSERT INTO lane_queue VALUES (?, ?, ?, ?, ?)", [
        ("blocked", None, "pending", lane_queue._iso(now), lane_queue._iso(now + timedelta(days=1))),
        ("ready", "fresh", "pending", lane_queue._iso(now), None),
    ])

    @contextmanager
    def receipt_queue_connection():
        yield connection

    with patch.object(lane_queue, "_queue_op", side_effect=receipt_queue_connection), \
         patch("spendguard.manage.admission.admission_accessors.resolve_gate_status", return_value={"fresh": True}), \
         patch.object(lane_queue, "_queue_bound_intents_for_signature", return_value={"ready"}):
        output = "\n".join(lane_queue._queue_receipt_visibility_lines([]))
    connection.close()
    assert "drain onto idle lanes" in output and "ungated" in output


def test_receipt_queue_line_matches_frozen_reference_layout():
    depth = {"pending": 2, "leased": 1, "failed": 1, "parked": 1}
    with patch.object(lane_queue, "queue_depth", return_value=depth), \
         patch.object(lane_queue, "queue_gate_blocked_summary", return_value=[]):
        lines = lane_queue._queue_receipt_visibility_lines([])
    assert lines == ["lane queue: 2 pending · 1 leased · 1 failed  "
                     "(drain onto idle lanes: spendguard lanes --drain)"]


def test_receipt_queue_depth_error_reason():
    failures = []
    with patch.object(lane_queue, "_queue_op", side_effect=ValueError("broken queue")):
        output = "\n".join(lane_queue._queue_receipt_visibility_lines(failures))
    assert "lane queue unavailable: ValueError: broken queue" in output
    assert failures


def test_receipt_lane_complete_format_stays_unchanged():
    lanes = {f"lane-{number}": {"calls": number + 1} for number in range(PROJECT_LIMIT)}
    assert receipt_render._lane_seg({"lanes": lanes}) == "lane-5 6× · lane-4 5× · lane-3 4× · lane-2 3×"


def test_receipt_breakdown_complete_format_stays_unchanged():
    projects = {f"project-{number}": {"month": number + 1} for number in range(PROJECT_LIMIT)}
    with patch.object(receipt_render, "_est_breakdown", return_value=projects):
        result = receipt_render._breakdown_line("repo")
    assert result == receipt_render._INDENT + "  └ " + " · ".join(
        f"project-{number} {receipt_render._k(number + 1)}" for number in range(5, 1, -1))


def test_receipt_plan_complete_format_stays_unchanged():
    plans = [{"name": f"plan-{number}"} for number in range(PROJECT_LIMIT)]
    with patch.object(receipt_tally.config, "_cfg_get", return_value=plans):
        assert receipt_tally._plan_label() == "Subscription (plan-0 + plan-1 + plan-2, …)"


if __name__ == "__main__":
    test_receipt_queue_line_matches_frozen_reference_layout()
    test_receipt_lane_complete_format_stays_unchanged()
    test_receipt_breakdown_complete_format_stays_unchanged()
    test_receipt_plan_complete_format_stays_unchanged()
    test_receipt_project_omission_count()
    test_receipt_failed_queue_keeps_reference_line()
    test_receipt_queue_advice_by_state()
    test_receipt_gate_timeout_exposes_unknown_count()
    test_receipt_queue_depth_error_reason()
    test_receipt_parked_ungated_rows_counted_once()
    print("receipt visibility stage 1: passed")
