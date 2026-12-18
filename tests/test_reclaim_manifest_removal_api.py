"""Manifest identity and durable deletion progress for detached reclaim trees."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-manifest-removal-api-")

from pathlib import Path
import sqlite3
import tempfile
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from spendguard.platform.home_reclaim_walk_manifest import ReclaimWalkManifest
from spendguard.platform.home_reclaim_manifest_removal import reclaim_manifest_check_open_paths
from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred
from spendguard.platform.home_reclaim_references import RECLAIM_REMOVING


def test_empty_open_snapshot_does_not_read_manifest_identities():
    class IdentityReadForbidden:
        def remaining_identities(self):
            raise AssertionError("empty snapshot must not read manifest identities")

    reclaim_manifest_check_open_paths(Path("candidate"), set(), IdentityReadForbidden())


def test_expired_discovery_or_identity_defers_before_accounting():
    from spendguard.platform import home_reclaim_manifest_removal as removal
    from spendguard.platform import home_reclaim_mount_snapshot as mounts

    def check_expired_removal_phase(expired_phase):
        pending = Path("candidate")
        entry = {"pending": str(pending), "category": "cache", "confirmed": True,
                 "state": RECLAIM_REMOVING, "walk_cycle": "cycle"}
        journal = SimpleNamespace(entries=[entry], verify_pending=lambda path: None)
        policy = {"_reclaim_journal": journal, "_reclaim_deadline_at": 1,
                  "_reclaim_mount_points": [], "_reclaim_open_paths": set()}
        manifest = MagicMock()
        manifest.prepare_removal_accounting.side_effect = AssertionError("accounting began after deadline")
        expired = [False]

        def check_deadline(deadline):
            if expired[0]:
                raise ReclaimTickDeferred("deadline")

        def complete_discovery():
            expired[0] = expired_phase == "discovery"
            return True

        def check_open(*args):
            expired[0] = expired_phase == "identity"

        manifest.discovery_complete.side_effect = complete_discovery
        with patch.object(removal.ReclaimWalkManifest, "resume", return_value=manifest), \
             patch.object(mounts, "reclaim_check_mount_boundaries"), \
             patch.object(removal, "reclaim_manifest_check_deadline", side_effect=check_deadline), \
             patch.object(removal, "reclaim_manifest_check_open_paths", side_effect=check_open):
            try:
                removal.reclaim_resume_confirmed_manifests(Path("home"), policy, {"cache": [pending]})
            except ReclaimTickDeferred:
                pass
            else:
                raise AssertionError("expired phase must defer")
        manifest.prepare_removal_accounting.assert_not_called()
        manifest.close_reclaim_walk_manifest.assert_called_once()

    for phase in ("discovery", "identity"):
        check_expired_removal_phase(phase)


def test_manifest_reroot_and_directory_deletion_progress():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        original = home / "original"
        (original / "nested").mkdir(parents=True)
        (original / "nested" / "file").write_text("data")
        (original / "sibling").write_text("data")
        manifest = ReclaimWalkManifest.start(home, original)
        while manifest.list_next_directory():
            pass
        cycle = manifest.cycle_id
        identities = manifest.remaining_identities()
        manifest.close_reclaim_walk_manifest()
        pending = home / "pending"
        original.rename(pending)
        assert ReclaimWalkManifest.find_for_root(home, original) == cycle
        manifest = ReclaimWalkManifest.resume(home, cycle, root=pending)
        assert manifest.remaining_identities() == identities
        unit = manifest.deletion_units()
        assert [row[0] for row in unit] == ["nested/file"]
        manifest.mark_unlinking([unit[0][0]])
        manifest.close_reclaim_walk_manifest()
        manifest = ReclaimWalkManifest.resume(home, cycle)
        assert manifest.deletion_units()[0][-1] == 1
        assert manifest.remaining_identities() == identities
        manifest.drop_rows(["nested/file"])
        assert [row[0] for row in manifest.deletion_units()] == ["sibling", "nested"]
        assert [row[0] for row in manifest.deletion_units(before=".")] == ["."]
        manifest.discard()
        assert ReclaimWalkManifest.find_for_root(home, pending) is None
        assert not list(home.glob(".reclaim-walk-*.sqlite3*"))


def test_manifest_rejects_replaced_reroot_and_discards_journal():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        original = home / "original"
        original.mkdir()
        manifest = ReclaimWalkManifest.start(home, original)
        cycle = manifest.cycle_id
        manifest.close_reclaim_walk_manifest()
        original.rename(home / "actual")
        original.mkdir()
        try:
            ReclaimWalkManifest.resume(home, cycle, root=original)
        except (OSError, ValueError):
            pass
        else:
            raise AssertionError("replaced root must not gain manifest authority")
        unchanged = ReclaimWalkManifest.resume(home, cycle)
        assert unchanged.root == original
        unchanged.close_reclaim_walk_manifest()
        manifest = ReclaimWalkManifest.resume(home, cycle, root=home / "actual")
        journal = home / (".reclaim-walk-" + cycle + ".sqlite3-journal")
        journal.write_text("orphan")
        manifest.discard()
        assert not journal.exists()


def test_legacy_manifest_cannot_authorize_removal():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        root.mkdir()
        cycle = uuid.uuid4().hex
        info = root.stat()
        with sqlite3.connect(home / (".reclaim-walk-" + cycle + ".sqlite3")) as connection:
            connection.execute("CREATE TABLE cycle (root TEXT NOT NULL)")
            connection.execute("CREATE TABLE entries (path TEXT PRIMARY KEY, device INTEGER NOT NULL, "
                               "inode INTEGER NOT NULL, mode INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, "
                               "size INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, blocks INTEGER NOT NULL, "
                               "links INTEGER NOT NULL)")
            connection.execute("CREATE TABLE queue (position INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)")
            connection.execute("INSERT INTO cycle VALUES (?)", (str(root),))
            connection.execute("INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (".", info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns,
                                info.st_size, info.st_ctime_ns, info.st_blocks, info.st_nlink))
            connection.execute("INSERT INTO queue (path) VALUES (?)", (".",))
        manifest = ReclaimWalkManifest.resume(home, cycle)
        try:
            manifest.list_next_directory()
        except ValueError:
            pass
        else:
            raise AssertionError("legacy manifest must not authorize traversal")
        manifest.close_reclaim_walk_manifest()
        try:
            ReclaimWalkManifest.resume(home, cycle, root=root)
        except ValueError:
            pass
        else:
            raise AssertionError("legacy manifest must not authorize removal")


if __name__ == "__main__":
    test_empty_open_snapshot_does_not_read_manifest_identities()
    test_expired_discovery_or_identity_defers_before_accounting()
    test_manifest_reroot_and_directory_deletion_progress()
    test_manifest_rejects_replaced_reroot_and_discards_journal()
    test_legacy_manifest_cannot_authorize_removal()
