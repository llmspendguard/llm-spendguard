"""Content bodies survive incremental migration and disappear with their last row."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-content-addressed-")
import datetime
import json
import random
import string
import sqlite3
import tempfile
from pathlib import Path

from spendguard.store.call_corpus import content_retention as retention
from spendguard.store.call_corpus.content_compression import compress_retained_text


def verify_content_addressed_retention():
    connection = sqlite3.connect(":memory:")
    retention._ensure_content_retention_schema(connection)
    assert connection.execute("SELECT COUNT(*) FROM sqlite_master WHERE name IN (?, ?, ?)",
                              (retention.CONTENT_MIGRATION_TABLE, retention.CONTENT_MIGRATION_PENDING_TABLE,
                               retention.CONTENT_MIGRATION_INSERT_TRIGGER)).fetchone()[0] == 0
    text = json.dumps("whole content " * 2000)
    old = "2000-01-01T00:00:00+00:00"
    recent = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    values = (text, text, json.dumps({"answer": "complete"}))
    for index, timestamp in enumerate((old, recent, recent)):
        connection.execute("INSERT INTO call_content VALUES(?,?,?,?,?,?)",
                           (str(index), str(index), timestamp, *values))
    connection.commit()
    before = [retention.read_retained_call_content(connection, str(index)) for index in range(3)]
    connection.execute("CREATE TRIGGER reject_content_migration BEFORE UPDATE ON call_content "
                       "BEGIN SELECT RAISE(ABORT, 'interrupted'); END")
    try:
        retention.migrate_retained_content_batch(connection, batch_rows=1)
        raise AssertionError("migration failure was hidden")
    except sqlite3.IntegrityError:
        pass
    assert connection.execute("SELECT COUNT(*) FROM call_content_body").fetchone()[0] == 0
    connection.execute("DROP TRIGGER reject_content_migration")
    assert retention.migrate_retained_content_batch(connection, batch_rows=1) == 1
    assert retention.read_retained_call_content(connection, "0") == before[0]
    assert retention.migrate_retained_content_batch(connection, batch_rows=1) == 1
    assert retention.migrate_retained_content_batch(connection, batch_rows=1) == 1
    completed_cursor = connection.execute("SELECT last_rowid FROM call_content_migration").fetchone()[0]
    assert retention.migrate_retained_content_batch(connection, batch_rows=1) == 0
    assert connection.execute("SELECT last_rowid FROM call_content_migration").fetchone()[0] == completed_cursor
    assert [retention.read_retained_call_content(connection, str(index)) for index in range(3)] == before
    body_count, stored_bytes = connection.execute(
        "SELECT COUNT(*),SUM(LENGTH(body)) FROM call_content_body").fetchone()
    assert body_count == 2
    source_bytes = sum(len(value.encode()) for value in values) * len(before)
    assert stored_bytes < source_bytes
    assert retention._purge_expired_content_rows(connection) == 1
    assert connection.execute("SELECT SUM(refs) FROM call_content_body").fetchone()[0] == 6
    connection.execute("UPDATE call_content SET ts=?", (old,))
    connection.commit()
    assert retention._purge_expired_content_rows(connection) == 2
    assert connection.execute("SELECT COUNT(*) FROM call_content_body").fetchone()[0] == 0
    cursor_before = connection.execute("SELECT last_rowid FROM call_content_migration").fetchone()[0]
    assert retention.migrate_retained_content_batch(connection, batch_rows=1) == 0
    assert connection.execute("SELECT last_rowid FROM call_content_migration").fetchone()[0] == cursor_before
    connection.execute("INSERT INTO call_content(rowid,id,call_id,ts,prompt_json,system_json,response_json) "
                       "VALUES(?,?,?,?,?,?,?)", (1, "late", "late", recent, *values))
    connection.commit()
    assert retention.migrate_retained_content_batch(connection, batch_rows=1) == 1
    assert retention.read_retained_call_content(connection, "late") == values
    assert retention.migrate_retained_content_batch(connection, batch_rows=1) == 0
    assert connection.execute("SELECT last_rowid FROM call_content_migration").fetchone()[0] == cursor_before
    connection.execute("INSERT INTO call_content(rowid,id,call_id,ts,prompt_json,system_json,response_json) "
                       "VALUES(?,?,?,?,?,?,?)", (2, "expired", "expired", old, *values))
    connection.commit()
    assert retention._purge_expired_content_rows(connection) == 1
    assert retention.migrate_retained_content_batch(connection, batch_rows=1) == 1
    assert connection.execute("SELECT COUNT(*) FROM call_content_migration_pending").fetchone()[0] == 0
    assert retention.migrate_retained_content_batch(connection, batch_rows=1) == 0
    print(f"OK content addressed: source={source_bytes} body={stored_bytes} ratio={stored_bytes/source_bytes:.6f}")


def measure_varied_content_fixture():
    connection = sqlite3.connect(":memory:")
    retention._ensure_content_retention_schema(connection)
    fixture_rows = 120
    distinct_prompts = 80
    payload_words = 45
    word_length = 8
    generator = random.Random(1729)
    prompts = [json.dumps(" ".join(
        "".join(generator.choices(string.ascii_lowercase, k=word_length))
        for _ in range(payload_words))) for _ in range(distinct_prompts)]
    system = json.dumps("Answer clearly and preserve all supplied evidence.")
    source_bytes = 0
    previous_storage_bytes = 0
    for index in range(fixture_rows):
        fields = (prompts[index % distinct_prompts], system,
                  json.dumps({"answer": prompts[index % distinct_prompts]}))
        source_bytes += sum(len(value.encode()) for value in fields)
        previous_storage_bytes += sum(len(compress_retained_text(value).encode()) for value in fields)
        references = tuple(retention._content_body_reference(connection, value) for value in fields)
        connection.execute("INSERT INTO call_content VALUES(?,?,?,?,?,?)",
                           (str(index), str(index), "recent", *references))
    connection.commit()
    body_bytes = connection.execute("SELECT SUM(LENGTH(body)) FROM call_content_body").fetchone()[0]
    reference_bytes = connection.execute(
        "SELECT SUM(LENGTH(prompt_json)+LENGTH(system_json)+LENGTH(response_json)) FROM call_content"
    ).fetchone()[0]
    assert body_bytes + reference_bytes < previous_storage_bytes
    print(f"OK varied fixture: plaintext={source_bytes} prior_compressed={previous_storage_bytes} "
          f"bodies={body_bytes} references={reference_bytes} "
          f"ratio={(body_bytes + reference_bytes)/previous_storage_bytes:.6f}")


def verify_content_migration_acquires_writer_before_snapshot():
    """A competing WAL writer cannot invalidate the migration's read snapshot."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "ledger.sqlite3"
        connection = sqlite3.connect(path, isolation_level=None)
        connection.execute("PRAGMA journal_mode=WAL")
        retention._ensure_content_retention_schema(connection)
        retention._ensure_content_migration_schema(connection)
        connection.execute("CREATE TABLE competing_writer(value INTEGER)")
        connection.execute("INSERT INTO call_content VALUES(?,?,?,?,?,?)",
                           ("id", "call", "recent", '"prompt"', '"system"', '"response"'))
        writer = sqlite3.connect(path, timeout=0, isolation_level=None)
        blocked = []

        def race_migration_cursor(statement):
            # The cursor read has established the migration's WAL snapshot.
            if statement.startswith("SELECT row_id FROM call_content_migration_pending"):
                try:
                    writer.execute("INSERT INTO competing_writer VALUES(1)")
                except sqlite3.OperationalError as error:
                    blocked.append(error.sqlite_errorcode == sqlite3.SQLITE_BUSY)

        connection.set_trace_callback(race_migration_cursor)
        try:
            assert retention.migrate_retained_content_batch(connection) == 1
            assert blocked == [True]
            assert retention.read_retained_call_content(connection, "call") == (
                '"prompt"', '"system"', '"response"')
        finally:
            writer.close()
            connection.close()


if __name__ == "__main__":
    verify_content_addressed_retention()
    measure_varied_content_fixture()
    verify_content_migration_acquires_writer_before_snapshot()
