"""An admitted fan task cannot be dispatched or submitted again."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-fan-at-most-once-")
from unittest.mock import patch
from spendguard import adapters, dispatch, lane_balance, lane_catalog, lane_bandit, lane_economics
from spendguard.manage.routing.lane_fan_coordination import FanAdmissionClock

TEST_INTENT = "fan-at-most-once"
TASK_DEADLINE = 24 * 60 * 60


def test_fan_admission_compare_and_set_refuses_second_commit():
    clock = FanAdmissionClock([0], admission_bound=TASK_DEADLINE, execution_bound=TASK_DEADLINE,
                              monotonic=lambda: 0.0)
    assert clock.record_fan_admission(0)
    assert not clock.record_fan_admission(0)


def test_admitted_failure_never_reaches_fallback_or_batch():
    calls = []
    batches = []
    def lost_connection(*args, **kwargs):
        assert lane_balance._execution_accessors.bulk_fan_admission_context.get()[1]()
        calls.append(args)
        return {"text": None, "reason": "broker_connection_lost_after_admission", "error": "connection lost"}

    with (patch.object(lane_catalog, "arms", return_value=[("first", "model"), ("second", "model")]),
          patch.object(lane_catalog, "lane_provider", return_value="provider"),
          patch.object(lane_bandit, "arm_stats", return_value={}),
          patch.object(lane_economics, "prompt_lane_reserved", return_value=False),
          patch.object(adapters, "_lane_cooling", return_value=False),
          patch.object(adapters, "call", side_effect=lost_connection),
          patch.object(dispatch, "lane_free", return_value=1),
          patch.object(dispatch, "_configured_lane_capacity", return_value=1),
          patch.object(dispatch, "acquire_or_none", return_value=0),
          patch.object(dispatch, "release")):
        rows = lane_balance.bulk_delegate(["task"], TEST_INTENT, force=True,
                                          deadline_s=TASK_DEADLINE, hedge_ms=0, on_miss="batch",
                                          batch_submit=lambda tasks: batches.append(tasks))
    assert len(calls) == 1, calls
    assert not batches, batches
    assert rows[0]["reason"] == "broker_connection_lost_after_admission", rows


if __name__ == "__main__":
    test_fan_admission_compare_and_set_refuses_second_commit()
    test_admitted_failure_never_reaches_fallback_or_batch()
    print("OK test_fan_at_most_once_admission")
