"""Readiness exposes recent failed attempts without inventing a rate threshold."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-readiness-failures-")


def test_lane_summary_exposes_recent_failures():
    from unittest.mock import patch
    from spendguard.platform import lanes
    from spendguard.analyze.measurement import lane_servability

    status = {"executor": "auto", "lanes": [{"lane": "test-lane", "enabled": True, "auth": "ok",
                                               "cli": "test-cli", "provider": "test-provider"}]}
    evidence = {"ok": 1, "total": 3, "ok_rate": 1 / 3, "degraded": False, "rejected": []}
    with patch.object(lanes, "lanes_status", return_value=status), \
         patch.object(lanes, "lane_metered_fallback_summary_line", return_value=None), \
         patch.object(lane_servability, "lane_readiness", return_value=evidence):
        lines = lanes.lane_summary_lines()
    assert any("2 recent failures" in line and "1/3" in line for line in lines)


if __name__ == "__main__":
    test_lane_summary_exposes_recent_failures()
    print("PASS recent lane failure visibility")
