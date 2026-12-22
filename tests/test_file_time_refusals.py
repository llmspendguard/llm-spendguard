"""Out-of-range file times cannot authorize archive or reclaim removal."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-file-time-refusals-")

import os
from datetime import datetime, timezone
from pathlib import Path
import tarfile
import tempfile
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform.home_reclaim_walk_manifest import ReclaimWalkManifest
from spendguard.platform.home_reclaim_abandoned_delegate_jobs import reclaim_tree_under_age
from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
from spendguard.platform.submission_audit_catalog import migrate_legacy_submission_audits
from spendguard.platform.submission_audit_legacy_archive import maintain_legacy_submission_archive

FUTURE_FILE_TIME_NS = 9_999_999_999_000_000_000
FILE_TIME_FIELDS = ("st_mtime_ns", "st_ctime_ns")


class OutsideSqliteTime:
    def __init__(self, stat, field):
        self.stat = stat
        self.field = field

    def __getattr__(self, name):
        return FUTURE_FILE_TIME_NS if name == self.field else getattr(self.stat, name)


def test_reclaim_rejects_unrepresentable_times_before_age_or_removal():
    for field in FILE_TIME_FIELDS:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            root = home / "candidate"
            root.mkdir()
            child = root / "retained"
            child.write_text("retained")
            original = Path.lstat

            def outside_root(path, *args, field=field, original=original, root=root, **kwargs):
                info = original(path, *args, **kwargs)
                return OutsideSqliteTime(info, field) if path == root else info

            with patch.object(Path, "lstat", outside_root):
                try:
                    ReclaimWalkManifest.start(home, root)
                except OSError as error:
                    assert str(root) in str(error)
                else:
                    raise AssertionError("reclaim accepted an out-of-range time")
            assert child.read_text() == "retained"


def test_queue_split_rejects_unrepresentable_times_by_name():
    for field in FILE_TIME_FIELDS:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            archive = home / lane_queue.QUEUE_ARCHIVE_FILENAME
            archive.write_text("")
            actual_stat = os.stat

            def outside_archive(path, *args, field=field, actual_stat=actual_stat, archive=archive, **kwargs):
                info = actual_stat(path, *args, **kwargs)
                return OutsideSqliteTime(info, field) if str(path) == str(archive) else info

            with patch.object(lane_queue.os, "stat", outside_archive):
                try:
                    lane_queue._queue_legacy_split_unit(str(archive), home / "index", home / "building")
                except OSError as error:
                    assert str(archive) in str(error)
                else:
                    raise AssertionError("queue split accepted an out-of-range time")
            assert archive.read_text() == ""


def verify_reclaim_file_time_refusal(capture):
    for field in FILE_TIME_FIELDS:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "retained"
            path.write_text("retained")
            original = Path.lstat

            def outside_file(candidate, *args, field=field, original=original, path=path, **kwargs):
                info = original(candidate, *args, **kwargs)
                return OutsideSqliteTime(info, field) if candidate == path else info

            with patch.object(Path, "lstat", outside_file):
                try:
                    if capture:
                        capture_reclaim_eligibility(path, "fixture", {"ephemeral": {}}, datetime.now(timezone.utc))
                    else:
                        reclaim_tree_under_age(path, datetime.now(timezone.utc).timestamp())
                except OSError as error:
                    assert str(path) in str(error)
                else:
                    raise AssertionError("reclaim evaluated a time outside SQLite range")
            assert path.read_text() == "retained"


def test_reclaim_age_rejects_unrepresentable_times():
    verify_reclaim_file_time_refusal(False)


def test_reclaim_capture_rejects_unrepresentable_times():
    verify_reclaim_file_time_refusal(True)


def verify_submission_file_time_refusal(operation, archive_target):
    for field in FILE_TIME_FIELDS:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            directory = home / "batch-gate-audits"
            directory.mkdir()
            archive = directory / "batch-gate-audits-fixture.tar.gz"
            with tarfile.open(archive, "w:gz"):
                pass
            source = home / "retained.gate.json"
            source.write_text('{}')
            actual_stat = Path.stat

            def outside_target(path, *args, field=field, actual_stat=actual_stat, archive=archive, source=source, **kwargs):
                info = actual_stat(path, *args, **kwargs)
                return OutsideSqliteTime(info, field) if path in (archive, source) else info

            with patch.object(Path, "stat", outside_target):
                target = archive if archive_target else source
                try:
                    operation(home)
                except OSError as error:
                    assert str(target) in str(error)
                else:
                    raise AssertionError("submission archive accepted an out-of-range time")
            assert archive.is_file() and source.is_file()


def test_submission_index_rejects_unrepresentable_times():
    verify_submission_file_time_refusal(maintain_legacy_submission_archive, True)


def test_submission_packing_rejects_unrepresentable_times():
    verify_submission_file_time_refusal(migrate_legacy_submission_audits, False)


if __name__ == "__main__":
    test_reclaim_rejects_unrepresentable_times_before_age_or_removal()
    test_queue_split_rejects_unrepresentable_times_by_name()
    test_reclaim_age_rejects_unrepresentable_times()
    test_reclaim_capture_rejects_unrepresentable_times()
    test_submission_index_rejects_unrepresentable_times()
    test_submission_packing_rejects_unrepresentable_times()
    print("file time refusals: PASS")
