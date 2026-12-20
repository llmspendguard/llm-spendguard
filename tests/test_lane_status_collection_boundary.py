"""A broken lane status row does not prevent other lanes from being probed."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-lane-status-boundary-")
from unittest.mock import patch

from spendguard.platform import lanes


def test_lane_status_exception_is_recorded_and_other_lanes_continue():
    def lane_spec(name):
        if name == "broken":
            raise OSError("lane registry evidence")
        return {"provider": name, "login": "login"}

    reasons = []
    with patch.object(lanes.lane_registry, "all_lanes", return_value=["broken", "working"]), \
         patch.object(lanes.lane_registry, "lane_spec", side_effect=lane_spec), \
         patch.object(lanes, "_lane_cli_presence", return_value=(False, None)), \
         patch.object(lanes, "_lane_auth", return_value="ok"), \
         patch.object(lanes, "_lane_mods", return_value={"working": object()}), \
         patch.object(lanes, "_scheduled_lane_probe", return_value={"lane": "working", "ok": True}), \
         patch.object(lanes, "_record_probe"):
        rows = lanes.probe(include_disabled=True, record_reason=reasons.append)
    by_lane = {row["lane"]: row for row in rows}
    assert by_lane["working"]["ok"]
    assert "OSError: lane registry evidence" in by_lane["broken"]["error"]
    assert by_lane["broken"]["error"] in reasons


if __name__ == "__main__":
    test_lane_status_exception_is_recorded_and_other_lanes_continue()
