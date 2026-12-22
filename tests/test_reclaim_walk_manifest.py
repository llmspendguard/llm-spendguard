"""Persistence and whole-directory boundaries for reclaim walk manifests."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reclaim-manifest-")

from pathlib import Path
from types import SimpleNamespace
import os
import tempfile
from unittest.mock import patch

from spendguard.platform.home_reclaim_manifest_evidence import reclaim_manifest_evidence
from spendguard.platform.home_reclaim_manifest_removal import reclaim_manifest_check_open_paths, reclaim_manifest_verify_entry
from spendguard.platform.home_reclaim_references import ReclaimReferenceRefusal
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


def test_reclaim_manifest_preserves_unsigned_file_identities():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        root.mkdir()
        real_lstat = Path.lstat
        real_fstat = os.fstat
        identity = 1 << 63

        def unsigned_identity(info):
            fields = ("st_mode", "st_mtime_ns", "st_size", "st_ctime_ns", "st_blocks", "st_nlink")
            return SimpleNamespace(st_dev=-identity, st_ino=identity, **{name: getattr(info, name) for name in fields})

        def root_lstat(path, *args, **kwargs):
            info = real_lstat(path, *args, **kwargs)
            return unsigned_identity(info) if path == root else info

        with patch.object(Path, "lstat", root_lstat), patch("os.fstat", side_effect=lambda fd: unsigned_identity(real_fstat(fd))):
            manifest = ReclaimWalkManifest.start(home, root)
            cycle = manifest.cycle_id
            manifest.close_reclaim_walk_manifest()
            manifest = ReclaimWalkManifest.resume(home, cycle, root=root)
            assert manifest.list_next_directory()
            assert manifest.remaining_identities() == {(-identity, -identity)}
            row = manifest.entries()[0]
            info = root.lstat()
            reclaim_manifest_verify_entry(row, info)
            manifest.prepare_removal_accounting()
            manifest.record_removal_intents([(row[0], info, 0)])
            evidence = reclaim_manifest_evidence(manifest, home, {}, False, 0, {(identity, identity)}, None)
            assert evidence.open_refusal is not None
            evidence = reclaim_manifest_evidence(manifest, home, {}, False, 0, {(-identity, -identity)}, None)
            assert evidence.open_refusal is not None
            for opened in ((identity, identity), (-identity, -identity)):
                try:
                    reclaim_manifest_check_open_paths(root, {opened}, manifest)
                except ReclaimReferenceRefusal:
                    pass
                else:
                    raise AssertionError("open identity was not refused")
            try:
                reclaim_manifest_check_open_paths(root, {(identity << 1, identity)}, manifest)
            except OSError:
                pass
            else:
                raise AssertionError("out-of-range identity was not refused")
            manifest.discard()


def test_open_file_identity_signed_and_unsigned_forms_are_refused():
    identity_sign_bit = 1 << 63
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        root.mkdir()
        (root / "open-file").touch()
        manifest = ReclaimWalkManifest.start(home, root)
        try:
            while not manifest.discovery_complete():
                manifest.list_next_directory()
            for device, inode, snapshot in ((-1, 1, ((1 << 64) - 1, 1)),
                                            (1, -identity_sign_bit, (1, identity_sign_bit))):
                with manifest.connection:
                    manifest.connection.execute("UPDATE entries SET device = ?, inode = ? WHERE path = ?",
                                                (device, inode, "open-file"))
                evidence = reclaim_manifest_evidence(manifest, home, {}, False, 0, {snapshot}, None)
                assert evidence.open_refusal is not None
                try:
                    reclaim_manifest_check_open_paths(root, {snapshot}, manifest)
                except ReclaimReferenceRefusal:
                    pass
                else:
                    raise AssertionError("open file was not protected")
        finally:
            manifest.discard()


if __name__ == "__main__":
    test_manifest_resumes_after_each_directory()
    test_manifest_refuses_replaced_queued_directory()
    test_reclaim_manifest_preserves_unsigned_file_identities()
    test_open_file_identity_signed_and_unsigned_forms_are_refused()
