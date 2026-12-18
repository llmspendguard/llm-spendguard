"""Persistence and whole-directory boundaries for reclaim walk manifests."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reclaim-manifest-")

from pathlib import Path
import tempfile

from spendguard.platform.home_reclaim_walk_manifest import ReclaimWalkManifest


def test_manifest_resumes_after_each_directory():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        (root / "child").mkdir(parents=True)
        (root / "child" / "file").write_text("content")
        manifest = ReclaimWalkManifest.start(home, root)
        cycle = manifest.cycle_id
        assert manifest.list_next_directory() is True
        assert manifest.progress() == (1, 1, False)
        try:
            manifest.entries()
        except RuntimeError:
            pass
        else:
            raise AssertionError("incomplete discovery must not expose entries")
        manifest.close_reclaim_walk_manifest()
        manifest = ReclaimWalkManifest.resume(home, cycle)
        assert manifest.list_next_directory() is True
        assert manifest.progress() == (2, 0, True)
        assert {entry[0] for entry in manifest.entries()} == {".", "child", "child/file"}
        assert manifest.list_next_directory() is False
        manifest.close_reclaim_walk_manifest()


def test_manifest_refuses_replaced_queued_directory():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        (root / "child").mkdir(parents=True)
        manifest = ReclaimWalkManifest.start(home, root)
        manifest.list_next_directory()
        (root / "child").rename(root / "old")
        (root / "child").mkdir()
        try:
            manifest.list_next_directory()
        except OSError:
            pass
        else:
            raise AssertionError("a replaced directory must not be listed")
        assert manifest.progress() == (1, 1, False)
        manifest.close_reclaim_walk_manifest()


if __name__ == "__main__":
    test_manifest_resumes_after_each_directory()
    test_manifest_refuses_replaced_queued_directory()
