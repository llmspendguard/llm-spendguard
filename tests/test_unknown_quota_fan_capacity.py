"""Unknown quota remains admissible while fan projections use concurrency."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-unknown-quota-fan-capacity-")

from unittest.mock import patch
from spendguard import lane_quota_cost as quota

UNKNOWN_CAPACITY_LANE = "unknown_capacity_fixture"
UNKNOWN_CAPACITY = 2
OTHER_CAPACITY_LANE = "other_capacity_fixture"
OTHER_CAPACITY = 1
UNKNOWN_QUOTA_ROW = {"lane": UNKNOWN_CAPACITY_LANE, "known": False, "remaining_pct": None, "buckets": []}


def test_unknown_quota_fan_exceeding_capacity_is_admitted():
    with (patch.object(quota.lane_economics, "economics", return_value=[]),
          patch.object(quota.lane_economics, "measured_lane_caps", return_value=[])):
        options = {"headroom_rows": [UNKNOWN_QUOTA_ROW], "token_costs": {},
                   "lane_capacities": {UNKNOWN_CAPACITY_LANE: UNKNOWN_CAPACITY}}
        result = quota.quota_preflight({UNKNOWN_CAPACITY_LANE: UNKNOWN_CAPACITY}, **options)
        assert result["ok"] and len(result["lanes"]) == 1
        larger = quota.quota_preflight({UNKNOWN_CAPACITY_LANE: UNKNOWN_CAPACITY + 1}, **options)
        assert larger["ok"] and not larger["refusals"]


def test_quota_fan_projection_uses_lane_capacity():
    lanes = [UNKNOWN_CAPACITY_LANE, OTHER_CAPACITY_LANE]
    capacity = {UNKNOWN_CAPACITY_LANE: UNKNOWN_CAPACITY, OTHER_CAPACITY_LANE: OTHER_CAPACITY}
    calls = sum(capacity.values())
    assert quota.planned_round_robin_lane_calls(calls, lanes, capacity) == capacity


if __name__ == "__main__":
    test_unknown_quota_fan_exceeding_capacity_is_admitted()
    test_quota_fan_projection_uses_lane_capacity()
