"""Legacy packed audits stay immutable and remain searchable by JSONL name."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-legacy-audit-archive-")

import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tarfile
import tempfile
from unittest.mock import patch

from spendguard.platform import submission_audit_catalog as catalog
from spendguard.platform.submission_audit_legacy_archive import (
    LEGACY_SUBMISSION_INDEX, maintain_legacy_submission_archive,
)


def test_legacy_audit_archive_index_and_catalog_gaps():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "batch-gate-audits"
        directory.mkdir()
        catalog.migrate_legacy_submission_audits(home)
        archive_path = directory / "batch-gate-audits-fixture.tar.gz"
        records = {"root/first.gate.json": {"jsonl": "/jobs/first.jsonl"},
                   "moved/nested/second.gate.json": {"jsonl": "/jobs/second.jsonl"}}
        with tarfile.open(archive_path, "w:gz") as archive:
            for name, record in records.items():
                payload = json.dumps(record).encode()
                member = tarfile.TarInfo(name)
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
        before = archive_path.read_bytes()
        old_records = {name: {"batch_id": None, "jsonl": jsonl} for name, jsonl in (
            ("first.gate.json", "/jobs/first.jsonl"),
            ("second.gate.json", "/jobs/second.jsonl"),
            ("missing.gate.json", "/jobs/missing.jsonl"))}
        old_catalog = {"records": old_records,
                       "digest": hashlib.sha256(json.dumps(old_records, sort_keys=True).encode()).hexdigest()}
        (home / (directory.name + ".index.json")).write_text(json.dumps(old_catalog))
        assert maintain_legacy_submission_archive(home)["indexed"] == 1
        partial = maintain_legacy_submission_archive(home, batch_size=1)
        assert not partial["complete"]
        assert not maintain_legacy_submission_archive(home, batch_size=1)["complete"]
        assert not maintain_legacy_submission_archive(home, batch_size=1)["complete"]
        result = maintain_legacy_submission_archive(home, batch_size=1)
        assert result["complete"]
        assert [gap["name"] for gap in result["gaps"]] == ["missing.gate.json"]
        with sqlite3.connect(directory / LEGACY_SUBMISSION_INDEX) as connection:
            resolutions = dict(connection.execute("SELECT name, state FROM resolutions"))
        assert resolutions == {"first.gate.json": "archive", "second.gate.json": "archive", "missing.gate.json": "gap"}
        with patch("tarfile.open", side_effect=AssertionError("lookup opened archive")):
            assert catalog.lookup_moved_submission_audits(home, jsonl_name="second.jsonl") == [records["moved/nested/second.gate.json"]]
            assert catalog.lookup_moved_submission_audits(home, batch_id="absent") == []
            assert maintain_legacy_submission_archive(home)["gaps"] == result["gaps"]
        assert archive_path.read_bytes() == before


if __name__ == "__main__":
    test_legacy_audit_archive_index_and_catalog_gaps()
    print("OK legacy submission audit archive")
