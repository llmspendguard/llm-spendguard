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
import time
from unittest.mock import patch

from spendguard.platform import submission_audit_catalog as catalog
from spendguard.platform.submission_audit_legacy_archive import (
    LEGACY_SUBMISSION_INDEX, lookup_legacy_submission_audits, maintain_legacy_submission_archive,
)

COMPACT_ARCHIVE_MEMBER_COUNT = 10_000
COMPACT_ARCHIVE_BYTES_PER_MEMBER = 400
COMPACT_ARCHIVE_PAYLOAD_LENGTH = 1200
INSUFFICIENT_PASS_BUDGET_SECONDS = 0.001
SUFFICIENT_PASS_BUDGET_SECONDS = 120


def test_legacy_audit_index_resumes_bounded_member_batches():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "batch-gate-audits"
        directory.mkdir()
        archive_path = directory / "batch-gate-audits-fixture.tar.gz"
        with tarfile.open(archive_path, "w:gz") as archive:
            for number in range(3):
                payload = json.dumps({"batch_id": str(number)}).encode()
                member = tarfile.TarInfo(f"moved/{number}.gate.json")
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
        assert not maintain_legacy_submission_archive(home, batch_size=1)["complete"]
        with sqlite3.connect(directory / LEGACY_SUBMISSION_INDEX) as connection:
            assert connection.execute("SELECT count(*) FROM members").fetchone() == (1,)
        assert not maintain_legacy_submission_archive(home, batch_size=1)["complete"]
        with sqlite3.connect(directory / LEGACY_SUBMISSION_INDEX) as connection:
            assert connection.execute("SELECT count(*) FROM members").fetchone() == (2,)
        while not maintain_legacy_submission_archive(home, batch_size=1)["complete"]:
            pass
        assert lookup_legacy_submission_audits(directory, batch_id="2") == [{"batch_id": "2"}]


def test_legacy_audit_index_stores_member_references_compactly():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "batch-gate-audits"
        directory.mkdir()
        archive_path = directory / "batch-gate-audits-fixture.tar.gz"
        with tarfile.open(archive_path, "w:gz") as archive:
            for number in range(COMPACT_ARCHIVE_MEMBER_COUNT):
                record = {"batch_id": str(number), "jsonl": f"/jobs/{number}.jsonl",
                          "payload": "x" * COMPACT_ARCHIVE_PAYLOAD_LENGTH}
                payload = json.dumps(record).encode()
                member = tarfile.TarInfo(f"moved/{number}.gate.json")
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
        assert maintain_legacy_submission_archive(home)["indexed"] == 1
        while not maintain_legacy_submission_archive(home)["complete"]:
            pass
        index_size = (directory / LEGACY_SUBMISSION_INDEX).stat().st_size
        print(f"legacy index {COMPACT_ARCHIVE_MEMBER_COUNT} rows: {index_size} bytes")
        assert index_size < (
            COMPACT_ARCHIVE_MEMBER_COUNT * COMPACT_ARCHIVE_BYTES_PER_MEMBER)
        assert lookup_legacy_submission_audits(directory, batch_id="1")[0]["batch_id"] == "1"


def test_legacy_audit_index_migration_verifies_before_replacement():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "batch-gate-audits"
        directory.mkdir()
        archive_path = directory / "batch-gate-audits-fixture.tar.gz"
        member_name = "moved/one.gate.json"
        payload = json.dumps({"batch_id": "one", "jsonl": "/jobs/one.jsonl",
                              "payload": "x" * COMPACT_ARCHIVE_PAYLOAD_LENGTH * 100}).encode()
        with tarfile.open(archive_path, "w:gz") as archive:
            member = tarfile.TarInfo(member_name)
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
        index = directory / LEGACY_SUBMISSION_INDEX
        with sqlite3.connect(index) as connection:
            connection.executescript("""
                CREATE TABLE archives (name TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER);
                CREATE TABLE members (archive TEXT, member TEXT, audit_basename TEXT, jsonl TEXT,
                    basename TEXT, batch_id TEXT, content BLOB, PRIMARY KEY (archive, member));
                CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO state VALUES ('ready', 'yes');
            """)
            connection.executescript("""
                CREATE INDEX legacy_submission_member_name ON members(audit_basename);
                CREATE INDEX legacy_submission_jsonl ON members(jsonl);
                CREATE INDEX legacy_submission_batch ON members(batch_id);
            """)
            stat = archive_path.stat()
            connection.execute("INSERT INTO archives VALUES (?, ?, ?)", (archive_path.name, stat.st_size, stat.st_mtime_ns))
            connection.execute("INSERT INTO members VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (archive_path.name, member_name, "one.gate.json", "/jobs/one.jsonl",
                                "one.jsonl", "one", b"different"))
        try:
            maintain_legacy_submission_archive(home)
            raise AssertionError("migration accepted different bytes")
        except RuntimeError as error:
            assert "mismatch" in str(error)
        with sqlite3.connect(index) as connection:
            assert connection.execute("SELECT content FROM members").fetchone() == (b"different",)
            connection.execute("UPDATE members SET content=?", (payload,))
        with patch("tarfile.open", wraps=tarfile.open) as open_archive:
            deferred = maintain_legacy_submission_archive(
                home, batch_size=1, deadline=time.monotonic() + INSUFFICIENT_PASS_BUDGET_SECONDS)
            assert deferred["deferred"] == "insufficient budget"
            assert open_archive.call_count == 0
            assert not (directory / (LEGACY_SUBMISSION_INDEX + ".compact-building")).exists()
            result = maintain_legacy_submission_archive(
                home, batch_size=1, deadline=time.monotonic() + SUFFICIENT_PASS_BUDGET_SECONDS)
            assert result["indexed"] == 1
            assert open_archive.call_count == 1
            with sqlite3.connect(directory / (LEGACY_SUBMISSION_INDEX + ".compact-building")) as staged:
                assert staged.execute("SELECT count(*) FROM members").fetchone() == (1,)
                assert not staged.execute("SELECT value FROM state WHERE key LIKE 'archive_progress:%'").fetchone()
        assert not maintain_legacy_submission_archive(home, deadline=time.monotonic() - 1)["complete"]
        with sqlite3.connect(index) as connection:
            assert connection.execute("SELECT content FROM members").fetchone() == (payload,)
        old_size = index.stat().st_size
        old_reader = sqlite3.connect(f"file:{index}?mode=ro", uri=True)
        old_reader.execute("SELECT content FROM members").fetchone()
        while not maintain_legacy_submission_archive(home, batch_size=1)["complete"]:
            pass
        assert old_reader.execute("SELECT content FROM members").fetchone() == (payload,)
        old_reader.close()
        print(f"legacy migration index: {old_size} -> {index.stat().st_size} bytes")
        assert index.stat().st_size < old_size
        with sqlite3.connect(index) as connection:
            assert "content" not in {row[1] for row in connection.execute("PRAGMA table_info(members)")}
        assert lookup_legacy_submission_audits(directory, batch_id="one") == [json.loads(payload)]



def test_legacy_migration_keeps_lookup_order_and_keys():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "batch-gate-audits"
        directory.mkdir()
        archive_path = directory / "batch-gate-audits-fixture.tar.gz"
        entries = [("moved/a.gate.json", {"batch_id": "same", "jsonl": "/jobs/shared.jsonl", "n": 1}),
                   ("moved/z.gate.json", {"batch_id": "same", "jsonl": "/other/shared.jsonl", "n": 2})]
        with tarfile.open(archive_path, "w:gz") as archive:
            for name, record in entries:
                content = json.dumps(record).encode()
                member = tarfile.TarInfo(name)
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
        with sqlite3.connect(directory / LEGACY_SUBMISSION_INDEX) as connection:
            connection.executescript("""
                CREATE TABLE archives (name TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER);
                CREATE TABLE members (archive TEXT, member TEXT, audit_basename TEXT, jsonl TEXT,
                    basename TEXT, batch_id TEXT, content BLOB, PRIMARY KEY (archive, member));
                CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO state VALUES ('ready', 'yes');
            """)
            stat = archive_path.stat()
            connection.execute("INSERT INTO archives VALUES (?, ?, ?)", (archive_path.name, stat.st_size, stat.st_mtime_ns))
            for name, record in reversed(entries):
                connection.execute("INSERT INTO members VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (archive_path.name, name, Path(name).name, record["jsonl"], Path(record["jsonl"]).name,
                     record["batch_id"], json.dumps(record).encode()))
            connection.executescript("""
                CREATE INDEX legacy_submission_member_name ON members(audit_basename);
                CREATE INDEX legacy_submission_jsonl ON members(jsonl);
                CREATE INDEX legacy_submission_batch ON members(batch_id);
            """)
        lookups = ({}, {"batch_id": "same"}, {"jsonl_name": "shared.jsonl"},
                   {"jsonl_name": "/jobs/shared.jsonl"}, {"batch_id": "other"},
                   {"batch_id": "same", "jsonl_name": "shared.jsonl"},
                   {"batch_id": "same", "jsonl_name": "/jobs/shared.jsonl"})
        expected = [lookup_legacy_submission_audits(directory, **query) for query in lookups]
        with sqlite3.connect(directory / LEGACY_SUBMISSION_INDEX) as connection:
            connection.execute("DROP INDEX legacy_submission_batch")
            connection.execute("CREATE INDEX extra_batch_index ON members(batch_id, jsonl)")
        try:
            maintain_legacy_submission_archive(home, batch_size=1)
            raise AssertionError("migration accepted an unsupported lookup plan")
        except RuntimeError as error:
            assert "unsupported lookup plan" in str(error)
        with sqlite3.connect(directory / LEGACY_SUBMISSION_INDEX) as connection:
            connection.execute("DROP INDEX extra_batch_index")
            connection.execute("CREATE INDEX legacy_submission_batch ON members(batch_id)")
        assert [lookup_legacy_submission_audits(directory, **query) for query in lookups] == expected
        with patch("tarfile.open", wraps=tarfile.open) as open_archive:
            maintain_legacy_submission_archive(home, batch_size=1,
                deadline=time.monotonic() + SUFFICIENT_PASS_BUDGET_SECONDS)
            assert open_archive.call_count == 1
        with sqlite3.connect(directory / (LEGACY_SUBMISSION_INDEX + ".compact-building")) as staged:
            assert staged.execute("SELECT count(*) FROM members").fetchone() == (len(entries),)
            assert not staged.execute("SELECT value FROM state WHERE key LIKE 'archive_progress:%'").fetchone()
        while not maintain_legacy_submission_archive(home, batch_size=1)["complete"]:
            pass
        assert [lookup_legacy_submission_audits(directory, **query) for query in lookups] == expected


def test_legacy_audit_archive_index_and_catalog_gaps():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "batch-gate-audits"
        directory.mkdir()
        catalog.migrate_legacy_submission_audits(home)
        archive_path = directory / "batch-gate-audits-fixture.tar.gz"
        records = {"root/first.gate.json": {"jsonl": "/jobs/first.jsonl", "batch_id": "shared"},
                   "moved/nested/second.gate.json": {"jsonl": "/jobs/second.jsonl", "batch_id": "shared"}}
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
        with patch("tarfile.open", wraps=tarfile.open) as open_archive:
            assert catalog.lookup_moved_submission_audits(home, jsonl_name="second.jsonl") == [records["moved/nested/second.gate.json"]]
            assert catalog.lookup_moved_submission_audits(home, batch_id="absent") == []
            assert maintain_legacy_submission_archive(home)["gaps"] == result["gaps"]
            assert open_archive.call_count == 1
            assert catalog.lookup_moved_submission_audits(home, batch_id="shared") == list(records.values())
            assert open_archive.call_count == 2
        assert archive_path.read_bytes() == before


if __name__ == "__main__":
    test_legacy_audit_index_resumes_bounded_member_batches()
    test_legacy_audit_index_stores_member_references_compactly()
    test_legacy_audit_index_migration_verifies_before_replacement()
    test_legacy_migration_keeps_lookup_order_and_keys()
    test_legacy_audit_archive_index_and_catalog_gaps()
    print("OK legacy submission audit archive")
