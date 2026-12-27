"""Submission audit packing retains bytes and keeps lookup keys searchable."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-submission-pack-")

import gzip
import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.platform import submission_audit_catalog as catalog


def test_submission_pack_preserves_root_and_moved_files():
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp)
        directory = home / "batch-gate-audits"
        directory.mkdir()
        originals = {}
        for number, parent in enumerate((home, directory)):
            path = parent / f"{number}.gate.json"
            content = json.dumps({"batch_id": str(number), "jsonl": f"/jobs/{number}.jsonl"}).encode()
            path.write_bytes(content)
            originals[str(path.relative_to(home))] = content
        assert catalog.migrate_legacy_submission_audits(home) == len(originals)
        assert not list(home.glob("*.gate.json"))
        assert not list(directory.glob("*.gate.json"))
        segments = list(directory.glob("segment-*.jsonl.gz"))
        assert len(segments) == 1
        with gzip.open(segments[0], "rb") as stream:
            rows = [json.loads(line) for line in stream]
        import base64
        assert {row["name"]: base64.b64decode(row["source_b64"]) for row in rows} == originals
        for number in range(len(originals)):
            assert catalog.lookup_moved_submission_audits(home, batch_id=str(number)) == [
                {"batch_id": str(number), "jsonl": f"/jobs/{number}.jsonl"}]
            assert catalog.lookup_moved_submission_audits(home, jsonl_name=f"{number}.jsonl")


def test_submission_pack_does_not_delete_before_segment_verification():
    from spendguard.platform import submission_audit_packing as packing
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp)
        source = home / "retained.gate.json"
        source.write_text(json.dumps({"batch_id": "batch"}))
        with patch.object(packing, "publish_verified_gzip_segment", side_effect=OSError("verification failed")):
            try:
                catalog.migrate_legacy_submission_audits(home)
            except OSError:
                pass
            else:
                raise AssertionError("verification failure did not propagate")
        assert source.is_file()
        assert catalog.migrate_legacy_submission_audits(home) == 1


def test_live_submission_pack_reuses_segment_and_recovers_uncommitted_tail():
    from spendguard.platform import submission_audit_packing as packing
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp)
        directory = home / "batch-gate-audits"
        audit = directory / "job.gate.json"
        catalog.publish_indexed_submission_audit(audit, {"jsonl": "/jobs/job.jsonl"})
        active = directory / packing.SUBMISSION_PACK_ACTIVE
        with active.open("ab") as stream:
            stream.write(b"interrupted append")
        catalog.publish_indexed_submission_audit(audit, {"jsonl": "/jobs/job.jsonl", "batch_id": "batch"})
        assert not audit.exists()
        assert len(list(directory.glob("*.jsonl.gz"))) == 1
        assert catalog.lookup_moved_submission_audits(home, batch_id="batch") == [
            {"jsonl": "/jobs/job.jsonl", "batch_id": "batch"}]


def test_submission_pack_index_connections_are_closed():
    """Every connection closes explicitly, including successful read-only lookups."""
    opened = []

    class ObservedSubmissionPackConnection(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            opened.append(self)
            self.observed_closed = False

        def close(self):
            self.observed_closed = True
            super().close()

    real_connect = sqlite3.connect
    with tempfile.TemporaryDirectory() as temp, patch.object(
            sqlite3, "connect", lambda *args, **kwargs: real_connect(*args, factory=ObservedSubmissionPackConnection,
                                                                      **kwargs)):
        home = Path(temp)
        audit = home / "batch-gate-audits" / "job.gate.json"
        catalog.publish_indexed_submission_audit(audit, {"jsonl": str(home / "job.jsonl"), "batch_id": audit.stem})
        legacy = home / "legacy.gate.json"
        legacy.write_text(json.dumps({"batch_id": legacy.stem}))
        assert catalog.migrate_legacy_submission_audits(home) == 1
        assert catalog.lookup_moved_submission_audits(home, batch_id=legacy.stem) == [{"batch_id": legacy.stem}]
        assert catalog.maintain_submission_audit_catalog_batch(home)["complete"]
        assert opened
        assert all(connection.observed_closed for connection in opened), [
            connection.observed_closed for connection in opened]


if __name__ == "__main__":
    test_submission_pack_preserves_root_and_moved_files()
    test_submission_pack_does_not_delete_before_segment_verification()
    test_live_submission_pack_reuses_segment_and_recovers_uncommitted_tail()
    test_submission_pack_index_connections_are_closed()
    print("OK submission audit packing")
