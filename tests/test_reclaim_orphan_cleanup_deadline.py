"""Orphan cleanup must yield when a scheduled reclaim tick expires."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reclaim-orphan-deadline-")

from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from _private_module_time import private_module_time

from spendguard.platform import home_reclaim
from spendguard.platform import home_reclaim_allocation_ownership
from spendguard.platform import home_reclaim_manifest_removal
from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred
from spendguard.platform.home_reclaim_walk_manifest import (
    ReclaimWalkManifest, sweep_orphan_reclaim_walk_manifests,
)

RECLAIM_ORPHAN_TEST_DEADLINE = 100.0


def test_reclaim_orphan_sweep_checks_tick_deadline():
    with tempfile.TemporaryDirectory() as scratch:
        clock = [RECLAIM_ORPHAN_TEST_DEADLINE - 1]
        reached = []

        def expired_sweep(home, journal, check_deadline):
            reached.append(True)
            clock[0] = RECLAIM_ORPHAN_TEST_DEADLINE
            check_deadline()

        with patch.object(home_reclaim, "time", private_module_time(home_reclaim, monotonic=lambda: clock[0])), \
             patch.object(home_reclaim_manifest_removal, "time", private_module_time(
                 home_reclaim_manifest_removal, monotonic=lambda: clock[0])), \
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
        root.rmdir()
        journal = SimpleNamespace(entries=[])

        def run_single_discard():
            initial = sum(path.exists() for path in files.values())

            def check():
                if sum(path.exists() for path in files.values()) < initial:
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




def test_reclaim_orphan_sweep_bounds_listing_and_decisions():
    import os

    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        root.mkdir()
        for _ in range(3):
            manifest = ReclaimWalkManifest.start(home, root)
            manifest.close_reclaim_walk_manifest()
        root.rmdir()
        original_scandir = os.scandir
        listings = []
        deadline = [False]

        def timed_listing(path):
            listings.append(path)
            deadline[0] = True
            return original_scandir(path)

        def check():
            if deadline[0]:
                raise ReclaimTickDeferred("tick expired")

        with patch("spendguard.platform.home_reclaim_walk_manifest.os.scandir", side_effect=timed_listing):
            try:
                sweep_orphan_reclaim_walk_manifests(home, SimpleNamespace(entries=[]), check)
            except ReclaimTickDeferred:
                pass
            else:
                raise AssertionError("sweep did not defer after its listing")
        assert len(listings) == 1
        assert len(list(home.glob("*.sqlite3"))) == 3
        deadline[0] = False
        original_unlink = Path.unlink
        decisions = []

        def timed_unlink(path, *args, **kwargs):
            decisions.append(path)
            deadline[0] = True
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", timed_unlink):
            try:
                sweep_orphan_reclaim_walk_manifests(home, SimpleNamespace(entries=[]), check)
            except ReclaimTickDeferred:
                pass
            else:
                raise AssertionError("sweep did not defer after its decision")
        assert len(decisions) == 1
        assert len(list(home.glob("*.sqlite3"))) == 2


def test_reclaim_orphan_restart_preserves_live_and_referenced_manifests():
    import os
    import subprocess
    import sys

    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        paths = []
        cycles = []
        for number in range(4):
            root = home / str(number)
            root.mkdir()
            manifest = ReclaimWalkManifest.start(home, root)
            cycles.append(manifest.cycle_id)
            paths.append(Path(manifest.connection.execute("PRAGMA database_list").fetchone()[2]))
            manifest.close_reclaim_walk_manifest()
            if number != 0:
                root.rmdir()
        journal = SimpleNamespace(entries=[{"walk_cycle": cycles[1]}])

        def check():
            if not paths[2].exists() or not paths[3].exists():
                raise ReclaimTickDeferred("tick expired")

        try:
            sweep_orphan_reclaim_walk_manifests(home, journal, check)
        except ReclaimTickDeferred:
            pass
        else:
            raise AssertionError("sweep did not defer mid-decision")
        command = ("from types import SimpleNamespace; "
                   "from spendguard.platform.home_reclaim_walk_manifest import sweep_orphan_reclaim_walk_manifests; "
                   "import os; sweep_orphan_reclaim_walk_manifests(os.environ['RECLAIM_TEST_HOME'], "
                   "SimpleNamespace(entries=[{'walk_cycle': os.environ['RECLAIM_TEST_CYCLE']}]), lambda: None)")
        env = dict(os.environ, RECLAIM_TEST_HOME=str(home), RECLAIM_TEST_CYCLE=cycles[1])
        subprocess.run([sys.executable, "-c", command], env=env, check=True)
        restarted = [path.exists() for path in paths]
        with tempfile.TemporaryDirectory() as control_scratch:
            control_home = Path(control_scratch)
            control_paths = []
            control_cycles = []
            for number in range(4):
                root = control_home / str(number)
                root.mkdir()
                manifest = ReclaimWalkManifest.start(control_home, root)
                control_cycles.append(manifest.cycle_id)
                control_paths.append(Path(manifest.connection.execute("PRAGMA database_list").fetchone()[2]))
                manifest.close_reclaim_walk_manifest()
                if number != 0:
                    root.rmdir()
            sweep_orphan_reclaim_walk_manifests(
                control_home, SimpleNamespace(entries=[{"walk_cycle": control_cycles[1]}]), lambda: None)
            assert restarted == [path.exists() for path in control_paths] == [True, True, False, False]

if __name__ == "__main__":
    test_reclaim_orphan_sweep_checks_tick_deadline()
    test_reclaim_orphan_sweep_resumes_and_rechecks_references()
    test_reclaim_orphan_sweep_bounds_listing_and_decisions()
    test_reclaim_orphan_restart_preserves_live_and_referenced_manifests()
