"""Scheduled reclaim removes orphaned manifests without losing live recovery state."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-manifest-orphan-sweep-")

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import time
from unittest.mock import patch

from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership
from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
from spendguard.platform.home_reclaim_intent_journal import ReclaimIntentJournal
from spendguard.platform.home_reclaim_references import RECLAIM_REMOVING, ReclaimReferenceUnknown
from spendguard.platform.home_reclaim_walk_manifest import ReclaimWalkManifest, sweep_orphan_reclaim_walk_manifests


def test_scheduled_reclaim_sweeps_orphans_but_preserves_referenced_manifest():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        orphan_root = home / "orphan"
        orphan_root.mkdir()
        orphan = ReclaimWalkManifest.start(home, orphan_root)
        orphan_file = Path(orphan.connection.execute("PRAGMA database_list").fetchone()[2])
        orphan.close_reclaim_walk_manifest()
        orphan_root.rmdir()
        orphan_journal = Path(str(orphan_file) + "-journal")
        orphan_journal.write_text("abandoned rollback journal")
        original = home / "distribution-wheels" / "active"
        original.mkdir(parents=True)
        now = datetime.now(timezone.utc)
        policy = home_reclaim._resolved_reclaim_policy(home)
        journal = ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal)
        journal.capture_evidence = capture_reclaim_eligibility(original, "distribution_wheels", policy, now, home)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, "distribution_wheels")
        original.rename(pending)
        manifest = ReclaimWalkManifest.start(home, pending)
        active_file = Path(manifest.connection.execute("PRAGMA database_list").fetchone()[2])
        journal.entries[0]["confirmed"] = True
        journal.entries[0]["walk_cycle"] = manifest.cycle_id
        manifest.close_reclaim_walk_manifest()
        journal.set_reclaim_state(pending, RECLAIM_REMOVING)
        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths",
                          return_value=ReclaimReferenceUnknown("unavailable")):
            home_reclaim.reclaim_home_artifacts(apply=True, home=str(home), _scheduled=True,
                                                _deadline_at=time.monotonic() + 30)
        assert not orphan_file.exists()
        assert not orphan_journal.exists()
        assert active_file.exists()
        assert pending.exists()
        assert ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal).entries


def test_orphan_sweep_retains_manifest_when_identity_cannot_be_read():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        root = home / "candidate"
        root.mkdir()
        manifest = ReclaimWalkManifest.start(home, root)
        manifest_path = Path(manifest.connection.execute("PRAGMA database_list").fetchone()[2])
        manifest.close_reclaim_walk_manifest()
        journal = ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal)
        with patch.object(ReclaimWalkManifest, "resume", side_effect=sqlite3.OperationalError("unavailable")):
            try:
                sweep_orphan_reclaim_walk_manifests(home, journal, lambda: None)
            except sqlite3.OperationalError:
                pass
            else:
                raise AssertionError("identity read failure was not surfaced")
        assert manifest_path.exists()


if __name__ == "__main__":
    test_scheduled_reclaim_sweeps_orphans_but_preserves_referenced_manifest()
    test_orphan_sweep_retains_manifest_when_identity_cannot_be_read()
