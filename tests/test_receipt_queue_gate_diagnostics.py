"""The receipt exposes blocked durable lane work and honest remediation."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-queue-gate-diagnostics-")
from unittest.mock import patch

from spendguard import lane_queue


def test_receipt_displays_ungated_queue_intents():
    groups = [{"intent": "fixture-intent", "count": 3, "oldest_ts": "2020-01-01T00:00:00+00:00", "reason": "missing signature"}]
    with patch.object(lane_queue, "queue_gate_blocked_summary", return_value=groups, create=True):
        lines = lane_queue.queue_gate_warning_lines()
    output = "\n".join(lines)
    assert "🔴" in output and "fixture-intent" in output and "3" in output
    assert "oldest" in output and "age" in output
    assert "gated_batch" in output and "estimate" in output and "test" in output and "eval" in output
    assert "no CLI" in output


def test_receipt_displays_overload_history():
    history = {"count": 4, "first_ts": "first", "last_ts": "last", "ceiling": 2.5}
    with patch.object(lane_queue, "read_overload_skip", return_value=history, create=True):
        output = "\n".join(lane_queue.queue_overload_warning_lines())
    assert "🔴" in output and "4" in output and "last" in output and "2.5" in output


if __name__ == "__main__":
    test_receipt_displays_ungated_queue_intents()
    test_receipt_displays_overload_history()
    print("receipt queue diagnostics: 2 passed")
