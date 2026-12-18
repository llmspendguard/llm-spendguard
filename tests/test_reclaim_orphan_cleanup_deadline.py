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
from spendguard.platform.home_reclaim_walk_manifest import (
    ReclaimWalkManifest, close_reclaim_orphan_discovery, sweep_orphan_reclaim_walk_manifests,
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




def test_reclaim_orphan_discovery_checks_each_directory_entry():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        for number in range(3):
            (home / str(number)).touch()
        original_scandir = __import__("os").scandir
        advanced = []

        class TimedListing:
            def __enter__(self):
                self.listing = original_scandir(home)
                return self

            def close(self):
                self.listing.close()

            def __iter__(self):
                return self

            def __next__(self):
                entry = next(self.listing)
                advanced.append(entry.name)
                return entry

        def check():
            if advanced:
                raise ReclaimTickDeferred("tick expired during directory discovery")

        with patch("spendguard.platform.home_reclaim_walk_manifest.os.scandir", side_effect=lambda *args: TimedListing().__enter__()):
            try:
                sweep_orphan_reclaim_walk_manifests(home, SimpleNamespace(entries=[]), check)
            except ReclaimTickDeferred:
                pass
            else:
                raise AssertionError("directory discovery ignored the deadline")
        assert len(advanced) == 1, advanced
        close_reclaim_orphan_discovery()


def test_reclaim_orphan_discovery_progresses_and_restarts():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        root.mkdir()
        manifest = ReclaimWalkManifest.start(home, root)
        orphan = Path(manifest.connection.execute("PRAGMA database_list").fetchone()[2])
        manifest.close_reclaim_walk_manifest()
        for number in range(3):
            (home / str(number)).touch()
        original_scandir = __import__("os").scandir
        read_this_tick = []
        opened = []

        class ProgressListing:
            def __init__(self, path):
                self.listing = original_scandir(path)
                opened.append(True)

            def __iter__(self):
                return self

            def __next__(self):
                entry = next(self.listing)
                read_this_tick.append(entry.name)
                return entry

            def close(self):
                self.listing.close()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        def check():
            if read_this_tick:
                raise ReclaimTickDeferred("tick expired during discovery")

        with patch("spendguard.platform.home_reclaim_walk_manifest.os.scandir", side_effect=ProgressListing):
            for tick in range(len(list(home.iterdir())) * 4):
                read_this_tick.clear()
                try:
                    sweep_orphan_reclaim_walk_manifests(home, SimpleNamespace(entries=[]), check)
                    break
                except ReclaimTickDeferred:
                    if tick == 1:
                        close_reclaim_orphan_discovery()
            else:
                raise AssertionError("directory discovery did not progress across ticks")
        assert not orphan.exists()
        assert len(opened) == 2, opened
        close_reclaim_orphan_discovery()


if __name__ == "__main__":
    test_reclaim_orphan_sweep_checks_tick_deadline()
    test_reclaim_orphan_sweep_resumes_and_rechecks_references()
    test_reclaim_orphan_discovery_checks_each_directory_entry()
    test_reclaim_orphan_discovery_progresses_and_restarts()
