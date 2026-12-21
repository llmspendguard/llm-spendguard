"""An already recorded attempt is not also counted as a refusal decision."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-refusal-dedup-")


def test_attempted_and_preflight_refusal_have_distinct_bases():
    from unittest.mock import patch
    from spendguard.generate.execution.vendor_call import _record_lane_metering_transition
    from spendguard.manage.admission import LaneUnavailableRefusal

    with patch("spendguard.analyze.measurement.record_decision") as record:
        for attempted in (True, False):
            try:
                _record_lane_metering_transition("test-lane", "miss:unknown", "test-model",
                                                 attempt_recorded=attempted)
            except LaneUnavailableRefusal:
                pass
        assert [call.kwargs["basis"] for call in record.call_args_list] == [
            "lane_failure_refusal", "lane_refusal"]


if __name__ == "__main__":
    test_attempted_and_preflight_refusal_have_distinct_bases()
    print("PASS lane refusal attempt deduplication")
