"""Manifest evidence matches existing tree checks and survives tick boundaries."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reclaim-evidence-")

from pathlib import Path
from itertools import repeat
import tempfile
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard.platform import home_reclaim_manifest_evidence
from spendguard.platform.home_reclaim import HomeReclaimRefusal, RECLAIM_DEFAULT_PROTECTION, _contained_tree_size
from spendguard.platform.home_reclaim_abandoned_delegate_jobs import reclaim_tree_under_age
from spendguard.platform.home_reclaim_allocation_ownership import check_reclaim_open_paths
from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred
from spendguard.platform.home_reclaim_manifest_evidence import reclaim_manifest_evidence
from spendguard.platform.home_reclaim_references import ReclaimReferenceRefusal
from spendguard.platform.home_reclaim_walk_manifest import ReclaimWalkManifest


def test_reclaim_evidence_matches_existing_checks():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        root.mkdir()
        (root / "old").write_text("payload")
        (root / "dangling").symlink_to("absent")
        (root / "link").symlink_to("old")
        manifest = ReclaimWalkManifest.start(home, root)
        while manifest.list_next_directory():
            pass
        cutoff = root.stat().st_mtime
        info = (root / "old").lstat()
        snapshot = {(info.st_dev, info.st_ino)}
        evidence = reclaim_manifest_evidence(manifest, home, RECLAIM_DEFAULT_PROTECTION, False, cutoff, snapshot, None)
        assert evidence.size == _contained_tree_size(root, home, RECLAIM_DEFAULT_PROTECTION)
        assert evidence.under_age == reclaim_tree_under_age(root, cutoff)
        try:
            check_reclaim_open_paths(root, snapshot)
        except ReclaimReferenceRefusal as error:
            assert evidence.open_refusal == str(error)
        else:
            raise AssertionError("expected open refusal")
        assert not evidence.foreign_device
        manifest.close_reclaim_walk_manifest()


def test_reclaim_evidence_resumes_and_reports_refusals():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        root.mkdir()
        for index in range(140):
            (root / f"file-{index:03}").write_text("data")
        (root / "spend.db").write_text("protected")
        manifest = ReclaimWalkManifest.start(home, root)
        while manifest.list_next_directory():
            pass
        root_device = root.lstat().st_dev
        with manifest.connection:
            manifest.connection.execute("UPDATE entries SET device = ? WHERE path = ?", (root_device + 1, "file-000"))
        expected = reclaim_manifest_evidence(manifest, home, RECLAIM_DEFAULT_PROTECTION, True, 0, set(), None)
        assert expected.foreign_device
        assert expected.path_refusal and "spend.db" in expected.path_refusal
        with manifest.connection:
            manifest.connection.execute("DELETE FROM reclaim_evidence_progress")
        deferred = 0
        while True:
            try:
                clock = repeat(0) if deferred >= 3 else [0, 1]
                with patch.object(home_reclaim_manifest_evidence, "time", private_module_time(
                        home_reclaim_manifest_evidence, monotonic=Mock(side_effect=clock))):
                    actual = reclaim_manifest_evidence(manifest, home, RECLAIM_DEFAULT_PROTECTION, True, 0, set(), 1)
                break
            except ReclaimTickDeferred:
                deferred += 1
                cycle = manifest.cycle_id
                manifest.close_reclaim_walk_manifest()
                manifest = ReclaimWalkManifest.resume(home, cycle)
        assert deferred >= 2
        assert actual == expected
        manifest.close_reclaim_walk_manifest()


def test_reclaim_evidence_dangling_symlink_refusal():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        root.mkdir()
        (root / "dangling").symlink_to("absent")
        manifest = ReclaimWalkManifest.start(home, root)
        while manifest.list_next_directory():
            pass
        evidence = reclaim_manifest_evidence(manifest, home, RECLAIM_DEFAULT_PROTECTION, True, 0, set(), None)
        try:
            _contained_tree_size(root, home, RECLAIM_DEFAULT_PROTECTION, protect_nested=True)
        except FileNotFoundError as error:
            assert evidence.symlink_refusal == str(error)
        else:
            raise AssertionError("expected dangling symlink refusal")
        manifest.close_reclaim_walk_manifest()


def test_reclaim_evidence_nested_protection_matches_tree_refusal():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        root.mkdir()
        (root / "spend.db").write_text("protected")
        manifest = ReclaimWalkManifest.start(home, root)
        while manifest.list_next_directory():
            pass
        evidence = reclaim_manifest_evidence(manifest, home, RECLAIM_DEFAULT_PROTECTION, True, 0, set(), None)
        try:
            _contained_tree_size(root, home, RECLAIM_DEFAULT_PROTECTION, protect_nested=True)
        except HomeReclaimRefusal as error:
            assert evidence.path_refusal == str(error)
        else:
            raise AssertionError("expected nested protection refusal")
        manifest.close_reclaim_walk_manifest()


def test_reclaim_resumed_evidence_rejects_nested_directory_changes():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        root = home / "candidate"
        nested = root / "nested"
        nested.mkdir(parents=True)
        for index in range(140):
            (nested / f"old-{index:03}").touch()
        manifest = ReclaimWalkManifest.start(home, root)
        while manifest.list_next_directory():
            pass
        try:
            with patch.object(home_reclaim_manifest_evidence, "time", private_module_time(
                    home_reclaim_manifest_evidence, monotonic=Mock(side_effect=[0, 1]))):
                reclaim_manifest_evidence(manifest, home, RECLAIM_DEFAULT_PROTECTION, True, 0, set(), 1)
        except ReclaimTickDeferred:
            pass
        else:
            raise AssertionError("expected evidence to span ticks")
        (nested / "spend.db").touch()
        try:
            reclaim_manifest_evidence(manifest, home, RECLAIM_DEFAULT_PROTECTION, True, 0, set(), None)
        except ReclaimTickDeferred:
            pass
        else:
            raise AssertionError("changed nested directory authorized stale evidence")


if __name__ == "__main__":
    test_reclaim_evidence_matches_existing_checks()
    test_reclaim_evidence_resumes_and_reports_refusals()
    test_reclaim_evidence_dangling_symlink_refusal()
    test_reclaim_evidence_nested_protection_matches_tree_refusal()
    test_reclaim_resumed_evidence_rejects_nested_directory_changes()
