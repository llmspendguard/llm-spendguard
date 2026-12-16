"""Cold archive lookups leave index repair to the maintenance owner."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-archive-lookup-background-")

import tempfile
import sqlite3
import json
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform import submission_audit_catalog


def check_archive_lookup_requires_background_repair():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        archive = home / lane_queue.QUEUE_ARCHIVE_FILENAME
        with patch.object(lane_queue, "_queue_archive_segment_paths", side_effect=AssertionError("scan")):
            try:
                lane_queue._queue_archive_index_lookup(str(archive), 1)
            except sqlite3.DatabaseError as error:
                assert "incomplete" in str(error)
            else:
                raise AssertionError("missing queue index was treated as complete")
        with patch.object(submission_audit_catalog.Path, "iterdir", side_effect=AssertionError("scan")):
            try:
                submission_audit_catalog.lookup_moved_submission_audits(home, batch_id="example")
            except RuntimeError as error:
                assert "incomplete" in str(error)
            else:
                raise AssertionError("missing index was treated as complete")


def check_submission_audit_owner_batches():
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY, SUBMISSION_AUDIT_SUFFIX
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        audits = home / SUBMISSION_AUDIT_DIRECTORY
        audits.mkdir()
        for name in ("first", "second"):
            (audits / (name + SUBMISSION_AUDIT_SUFFIX)).write_text(json.dumps({"batch_id": name}))
        for _ in range(2):
            assert submission_audit_catalog.maintain_submission_audit_catalog_batch(home, batch_size=1) == {
                "complete": False, "indexed": 1}
        assert submission_audit_catalog.maintain_submission_audit_catalog_batch(home, batch_size=1)["complete"]
        assert len(submission_audit_catalog.lookup_moved_submission_audits(home, batch_id="first")) == 1


def check_submission_rebuild_tracks_concurrent_publication():
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY, SUBMISSION_AUDIT_SUFFIX
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        audits = home / SUBMISSION_AUDIT_DIRECTORY
        audits.mkdir()
        audit = audits / ("entry" + SUBMISSION_AUDIT_SUFFIX)
        audit.write_text(json.dumps({"batch_id": "old"}))
        submission_audit_catalog.maintain_submission_audit_catalog_batch(home, batch_size=1)
        submission_audit_catalog.publish_indexed_submission_audit(audit, {"batch_id": "new"})
        while not submission_audit_catalog.maintain_submission_audit_catalog_batch(home, batch_size=1)["complete"]:
            pass
        assert submission_audit_catalog.lookup_moved_submission_audits(home, batch_id="new") == [audit]


if __name__ == "__main__":
    check_archive_lookup_requires_background_repair()
    check_submission_audit_owner_batches()
    check_submission_rebuild_tracks_concurrent_publication()
    print("OK archive lookups require background repair")
