"""Routing sees fresh pool health without contacting the broker."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home("sg-pool-lane-health-")
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard import lanes

POOL_HEALTH_TEST_NOW = 1000.0
POOL_HEALTH_TEST_INTERVAL = 10.0
POOL_HEALTH_TEST_DEGRADED = 2
POOL_HEALTH_TEST_SIZE = 5
POOL_HEALTH_TEST_KEY = "codex_pool_health"
POOL_HEALTH_TEST_LANE = "codex"


def test_lane_headroom_exposes_fresh_pool_health_and_marks_stale_unknown():
    health = {"asof": POOL_HEALTH_TEST_NOW, "health_interval_s": POOL_HEALTH_TEST_INTERVAL,
              "degraded_count": POOL_HEALTH_TEST_DEGRADED, "effective_size": POOL_HEALTH_TEST_SIZE}
    def read_test_state(name, default=None):
        return health if name == POOL_HEALTH_TEST_KEY else {"rows": [{"lane": POOL_HEALTH_TEST_LANE}]}
    with patch.object(lanes.config, "load_state", side_effect=read_test_state), \
            patch.object(lanes, "time", private_module_time(lanes, time=Mock(return_value=POOL_HEALTH_TEST_NOW))):
        row = lanes.lane_headroom(do_fetch=False)[0]
    assert row["pool_degraded_count"] == POOL_HEALTH_TEST_DEGRADED
    assert row["pool_effective_size"] == POOL_HEALTH_TEST_SIZE
    with patch.object(lanes.config, "load_state", side_effect=read_test_state), \
            patch.object(lanes, "time", private_module_time(
                    lanes, time=Mock(return_value=POOL_HEALTH_TEST_NOW + 3 * POOL_HEALTH_TEST_INTERVAL))):
        row = lanes.lane_headroom(do_fetch=False)[0]
    assert row["pool_degraded_count"] is None
    assert row["pool_effective_size"] is None


if __name__ == "__main__":
    test_lane_headroom_exposes_fresh_pool_health_and_marks_stale_unknown()
