"""Scheduled deadline runs must not detach newly discovered directories."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reclaim-deadline-directory-")

from pathlib import Path
import tempfile
from unittest.mock import patch

from spendguard.platform.home_reclaim import HomeReclaimRefusal
from spendguard.platform.home_reclaim_processing import reclaim_apply_selected_candidates


def test_reclaim_deadline_does_not_detach_new_directory():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        candidate = home / "candidate"
        candidate.mkdir()
        policy = {"_reclaim_deadline_at": 1}
        with patch("spendguard.platform.home_reclaim_processing.reclaim_prepare_candidate_capture", side_effect=AssertionError("new directory was prepared")) as prepare:
            reclaim_apply_selected_candidates(home, policy, None, {"caches": [(candidate, 0)]},
                                              {}, [], [], HomeReclaimRefusal, None)
        prepare.assert_not_called()
        assert candidate.is_dir()


if __name__ == "__main__":
    test_reclaim_deadline_does_not_detach_new_directory()
