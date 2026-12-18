"""Deadline reclaim resumes evidence and manual reclaim retains its traversal."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reclaim-evidence-wiring-")

from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership, home_reclaim_manifest_evidence
from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred
from spendguard.platform.home_reclaim_walk_manifest import ReclaimWalkManifest

RECLAIM_WIRING_DEADLINE_SECONDS = 60
RECLAIM_WIRING_LSOF_RESERVE_SECONDS = 0

RECLAIM_WIRING_INITIAL_TIME = "2020-01-01T00:00:00+00:00"
RECLAIM_WIRING_RESUMED_TIME = "2020-01-02T00:00:00+00:00"


def test_reclaim_deadline_evidence_resumes_with_fresh_inputs():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        candidate = home / "distribution-checkouts" / "candidate"
        candidate.mkdir(parents=True)
        opened = candidate / "open-file"
        opened.write_text("data")
        original = home_reclaim_manifest_evidence.reclaim_manifest_evidence
        evidence_calls = []

        def defer_after_evidence_checkpoint(*args, **kwargs):
            evidence = original(*args, **kwargs)
            evidence_calls.append(evidence)
            if len(evidence_calls) == 1:
                raise ReclaimTickDeferred("test evidence checkpoint")
            return evidence

        with patch("spendguard.store.configuration.home_dir", return_value=home), \
             patch.object(home_reclaim, "RECLAIM_LSOF_RESERVE_SECONDS_DEFAULT", RECLAIM_WIRING_LSOF_RESERVE_SECONDS), \
             patch.object(home_reclaim_allocation_ownership, "_reclaim_lsof_peak_seconds", RECLAIM_WIRING_LSOF_RESERVE_SECONDS), \
             patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", side_effect=[set(), {opened}]), \
             patch.object(home_reclaim_manifest_evidence, "reclaim_manifest_evidence", defer_after_evidence_checkpoint):
            first = home_reclaim.reclaim_home_artifacts(
                home=str(home), now_utc=RECLAIM_WIRING_INITIAL_TIME,
                _deadline_at=time.monotonic() + RECLAIM_WIRING_DEADLINE_SECONDS)
            assert first.get("status") == "deferred", first
            assert ReclaimWalkManifest.find_for_root(home, candidate) is not None
            second = home_reclaim.reclaim_home_artifacts(
                home=str(home), now_utc=RECLAIM_WIRING_RESUMED_TIME,
                _deadline_at=time.monotonic() + RECLAIM_WIRING_DEADLINE_SECONDS)
            assert second.get("status") != "deferred", second
            assert len(evidence_calls) == 2
            assert second["categories"]["distribution_checkouts"]["count"] == 0
            assert any(str(opened) in item["reason"] for item in second["refusals"]), second
            assert ReclaimWalkManifest.find_for_root(home, candidate) is not None


def test_reclaim_manual_run_bypasses_manifest_evidence():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        candidate = home / "distribution-checkouts" / "candidate"
        candidate.mkdir(parents=True)
        (candidate / "file").write_text("data")
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
             patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()), \
             patch.object(home_reclaim_manifest_evidence, "reclaim_manifest_evidence", side_effect=AssertionError):
            result = home_reclaim.reclaim_home_artifacts(home=str(home), now_utc=RECLAIM_WIRING_INITIAL_TIME)
        assert result.get("status") != "deferred", result
        assert ReclaimWalkManifest.find_for_root(home, candidate) is None


if __name__ == "__main__":
    test_reclaim_deadline_evidence_resumes_with_fresh_inputs()
    test_reclaim_manual_run_bypasses_manifest_evidence()
