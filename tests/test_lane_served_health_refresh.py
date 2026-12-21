"""A served lane supersedes a stale failed sweep, while auth alone does not."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-served-health-")


def test_served_lane_refreshes_sweep_health():
    from spendguard import reliability

    lane = "lane-health-refresh-test"
    reliability._persist_health({"lanes": {lane: {"reachable": False, "reason": "probe deadline", "causes": [
        {"kind": "failure", "source": lane, "reason": "probe deadline"}]}}}, None)
    reliability.note_lane_ok(lane, auth_only=True)
    row = reliability._health_current_event_row(reliability._health_db(), "lane", lane)
    assert row[0] == 0
    reliability.note_lane_ok(lane)
    row = reliability._health_current_event_row(reliability._health_db(), "lane", lane)
    assert row[0] == 1
    assert row[1] == "event-recovered"


if __name__ == "__main__":
    test_served_lane_refreshes_sweep_health()
    print("PASS lane served health refresh")
