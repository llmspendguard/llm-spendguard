"""The receipt refresh leaves a share of each maintenance tick to later work."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-share-")

from unittest.mock import patch  # noqa: E402

from _private_module_time import private_module_time

from spendguard.manage.token_operations import lane_queue  # noqa: E402
from spendguard.analyze import spend_reporting  # noqa: E402

RECEIPT_SHARE_TICK_SECONDS = 100.0
RECEIPT_SHARE_START = 10.0
RECEIPT_TEST_SHARE = 0.25


def test_receipt_share_preserves_time_for_following_maintenance():
    clock = [RECEIPT_SHARE_START]
    receipt_budgets = []
    following = []

    def advance_receipt(*, deadline_s, maintenance_interval_s):
        assert maintenance_interval_s > 0
        receipt_budgets.append(deadline_s)
        clock[0] += deadline_s
        return {"status": "deferred"}

    def run_selected(name, operation):
        if name == "receipt_render_snapshot":
            return operation()
        if name == "home_reclaim":
            following.append(clock[0])

    with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
         patch.object(lane_queue, "_release_drain_lock"), \
         patch.object(lane_queue, "RECEIPT_MAINTENANCE_SHARE", RECEIPT_TEST_SHARE, create=True), \
         patch.object(lane_queue, "time", private_module_time(lane_queue, monotonic=lambda: clock[0])), \
         patch.object(lane_queue, "maintain_ledger_space_report"), \
         patch.object(lane_queue, "read_background_maintenance_status", return_value={"latest": {}}), \
         patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_selected), \
         patch.object(lane_queue, "record_background_maintenance_outcome"), \
         patch.object(spend_reporting, "refresh_receipt_render_snapshot", side_effect=advance_receipt):
        lane_queue.run_queue_background_maintenance(deadline_at=RECEIPT_SHARE_START + RECEIPT_SHARE_TICK_SECONDS)

    assert receipt_budgets == [RECEIPT_SHARE_TICK_SECONDS * RECEIPT_TEST_SHARE]
    assert following and following[0] < RECEIPT_SHARE_START + RECEIPT_SHARE_TICK_SECONDS


if __name__ == "__main__":
    test_receipt_share_preserves_time_for_following_maintenance()
