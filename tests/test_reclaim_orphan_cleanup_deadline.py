"""Orphan cleanup must yield when a scheduled reclaim tick expires."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reclaim-orphan-deadline-")

from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.platform import home_reclaim
from spendguard.platform import home_reclaim_allocation_ownership
from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred
from spendguard.platform.home_reclaim_walk_manifest import ReclaimWalkManifest, sweep_orphan_reclaim_walk_manifests

RECLAIM_ORPHAN_TEST_DEADLINE = 100.0


def test_reclaim_orphan_sweep_checks_tick_deadline():
    with tempfile.TemporaryDirectory() as scratch:
        clock = [RECLAIM_ORPHAN_TEST_DEADLINE - 1]
        reached = []

        def expired_sweep(home, journal, check_deadline):
            reached.append(True)
            clock[0] = RECLAIM_ORPHAN_TEST_DEADLINE
            check_deadline()

        with patch.object(home_reclaim.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(home_reclaim_allocation_ownership, "capture_reclaim_budgeted_open_paths", return_value=set()), \
             patch("spendguard.platform.home_reclaim_walk_manifest.sweep_orphan_reclaim_walk_manifests", expired_sweep):
            report = home_reclaim.reclaim_home_artifacts(
                home=str(Path(scratch)), _scheduled=True, _deadline_at=RECLAIM_ORPHAN_TEST_DEADLINE)
        assert reached
        assert report["status"] == "deferred"


def test_reclaim_orphan_sweep_resumes_and_rechecks_references():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        root.mkdir()
        files = {}
        for _ in range(3):
            manifest = ReclaimWalkManifest.start(home, root)
            files[manifest.cycle_id] = Path(manifest.connection.execute("PRAGMA database_list").fetchone()[2])
            manifest.close_reclaim_walk_manifest()
        journal = SimpleNamespace(entries=[])

        def run_single_discard():
            calls = [0]

            def check():
                calls[0] += 1
                if calls[0] > 2:
                    raise ReclaimTickDeferred("tick expired")

            try:
                sweep_orphan_reclaim_walk_manifests(home, journal, check)
            except ReclaimTickDeferred:
                return False
            return True

        assert not run_single_discard()
        remaining = [cycle for cycle, path in files.items() if path.exists()]
        assert len(remaining) == 2
        protected = remaining[0]
        journal.entries.append({"walk_cycle": protected})
        for _ in range(4):
            if run_single_discard():
                break
        else:
            raise AssertionError("orphan cleanup did not resume")
        assert files[protected].exists()
        assert all(not path.exists() for cycle, path in files.items() if cycle != protected)


if __name__ == "__main__":
    test_reclaim_orphan_sweep_checks_tick_deadline()
    test_reclaim_orphan_sweep_resumes_and_rechecks_references()
