"""A lost admitted broker request cannot safely be repeated."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-broker-loss-")
from unittest.mock import Mock, patch

from _queue_gated_fixture import install_queue_fixture_gates
from spendguard.manage.token_operations import lane_queue, lane_recovery

BROKER_LOSS_REASON = "broker_connection_lost_after_admission"


def test_broker_loss_stops_lane_recovery():
    invoke = Mock(return_value={"error": "connection lost", "reason": BROKER_LOSS_REASON})
    proof = lane_recovery.LaneRecoveryProof("fixture")
    with patch.object(lane_recovery, "recovery_setting", return_value=3):
        result = lane_recovery.retry_free_lane(invoke, proof)
    assert result["reason"] == BROKER_LOSS_REASON
    invoke.assert_called_once_with()


def test_broker_loss_fails_durable_queue_without_retry():
    install_queue_fixture_gates(lane_queue)
    row = lane_queue.enqueue("broker-loss", "task", max_attempts=3)
    leased = lane_queue.lease(1)
    assert leased[0]["id"] == row
    assert lane_queue.settle(leased[0]["id"], {"error": "connection lost", "reason": BROKER_LOSS_REASON})
    assert lane_queue.queue_depth().get("failed") == 1
    assert not lane_queue.lease(1)


if __name__ == "__main__":
    test_broker_loss_stops_lane_recovery()
    test_broker_loss_fails_durable_queue_without_retry()
