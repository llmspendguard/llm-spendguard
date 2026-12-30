"""A queue lease sizes the selected intent, not a different pending plan."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-queue-selected-width-")

from spendguard.manage.token_operations import lane_queue
from _queue_gated_fixture import install_queue_fixture_gates


URGENT_TASK_COUNT = 3
URGENT_BATCH_WIDTH = 2
OTHER_BATCH_WIDTH = 40


def test_queue_lease_uses_selected_intent_width():
    install_queue_fixture_gates(lane_queue)
    lane_queue.enqueue("other", "other-task", priority=lane_queue.PRIORITY_BULK)
    for index in range(URGENT_TASK_COUNT):
        lane_queue.enqueue("urgent", f"urgent-task-{index}", priority=lane_queue.PRIORITY_INTERACTIVE)
    observed = []

    def selected_intent_width(intent, pending_count):
        observed.append((intent, pending_count))
        return URGENT_BATCH_WIDTH if intent == "urgent" else OTHER_BATCH_WIDTH

    rows = lane_queue.lease(selected_intent_width)
    assert observed == [("urgent", URGENT_TASK_COUNT)]
    assert len(rows) == URGENT_BATCH_WIDTH
    assert all(row["intent"] == "urgent" for row in rows)


if __name__ == "__main__":
    test_queue_lease_uses_selected_intent_width()
