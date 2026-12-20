"""Deadline-aborted lane probes must not replace real cached measurements."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-lane-deadline-cache-")

from unittest.mock import patch
from spendguard.platform import lanes


def test_completed_deadline_probe_preserves_cached_success():
    lane = "deadline-cache-fixture"
    lanes._record_probe(lane, True)
    previous = lanes._last_probe_ok(lane)
    aborted = {"lane": lane, "ok": False, "error": "overall deadline exceeded",
               "timed_out": True, "timeout_clipped": True, "latency_s": 0.0}
    with patch.object(lanes, "_lane_mods", return_value={lane: object()}), \
         patch.object(lanes, "_lane_probe_scheduling_facts", return_value={"workers": 1}), \
         patch.object(lanes, "lanes_status", return_value={"lanes": [{"lane": lane, "enabled": True}]}), \
         patch.object(lanes, "_scheduled_lane_probe", return_value=aborted):
        assert lanes.probe() == [aborted]
    assert lanes._last_probe_ok(lane) == previous


if __name__ == "__main__":
    test_completed_deadline_probe_preserves_cached_success()
