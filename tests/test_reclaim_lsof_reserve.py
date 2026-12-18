"""The scheduled reclaim snapshot respects its configured duration reserve."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reclaim-lsof-reserve-")

from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from spendguard.platform import home_reclaim
from spendguard.platform import home_reclaim_allocation_ownership

LSOF_TEST_RESERVE_SECONDS = 2.0
LSOF_TEST_REMAINING_SECONDS = 1.0
LSOF_TEST_DELAY_SECONDS = 0.4
LSOF_TEST_SHORT_REMAINING_SECONDS = 0.2


def test_reclaim_defers_before_slow_lsof_when_reserve_exceeds_remaining():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        candidate = home / "distribution-checkouts" / "candidate"
        candidate.mkdir(parents=True)
        (home / "claudecode_state.20260101T000000Z.test-state.json").touch()
        (home / "claudecode_state.20260102T000000Z.test-state.json").touch()
        original_setting = home_reclaim._reclaim_setting

        def reserve_setting(key, default, configured_home):
            if key == "lsof_reserve_seconds":
                return LSOF_TEST_RESERVE_SECONDS
            return original_setting(key, default, configured_home)

        def slow_snapshot(*args, **kwargs):
            time.sleep(LSOF_TEST_DELAY_SECONDS)
            return set()

        with patch.object(home_reclaim, "_reclaim_setting", side_effect=reserve_setting), \
             patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", side_effect=slow_snapshot) as capture:
            report = home_reclaim.reclaim_home_artifacts(
                home=str(home), _scheduled=True, _deadline_at=time.monotonic() + LSOF_TEST_REMAINING_SECONDS)
        assert report["status"] == "deferred"
        assert report["reason"] == "open-file listing reserve"
        capture.assert_not_called()


def test_reclaim_reserve_adapts_to_observed_lsof_duration():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        candidate = home / "distribution-checkouts" / "candidate"
        candidate.mkdir(parents=True)
        (home / "claudecode_state.20260101T000000Z.test-state.json").touch()
        (home / "claudecode_state.20260102T000000Z.test-state.json").touch()
        original_setting = home_reclaim._reclaim_setting

        def reserve_setting(key, default, configured_home):
            if key == "lsof_reserve_seconds":
                return 0.0
            return original_setting(key, default, configured_home)

        def slow_snapshot(*args, **kwargs):
            time.sleep(LSOF_TEST_DELAY_SECONDS)
            return set()

        with patch.object(home_reclaim_allocation_ownership, "_reclaim_lsof_peak_seconds", 0.0), \
             patch.object(home_reclaim, "_reclaim_setting", side_effect=reserve_setting), \
             patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", side_effect=slow_snapshot) as capture:
            home_reclaim.reclaim_home_artifacts(home=str(home))
            report = home_reclaim.reclaim_home_artifacts(
                home=str(home), _scheduled=True, _deadline_at=time.monotonic() + LSOF_TEST_SHORT_REMAINING_SECONDS)
        assert report["status"] == "deferred"
        assert report["reason"] == "open-file listing reserve"
        assert capture.call_count == 1


if __name__ == "__main__":
    test_reclaim_defers_before_slow_lsof_when_reserve_exceeds_remaining()
    test_reclaim_reserve_adapts_to_observed_lsof_duration()
