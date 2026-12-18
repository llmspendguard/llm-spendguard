"""Backfill preserves short values and advances past incompressible rows."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-compression-backfill-no-growth-")
import sqlite3

from spendguard.store.call_corpus.content_compression import compress_retained_text, decompress_retained_text
from spendguard.store.call_corpus.content_compression_backfill import (
    CONTENT_BACKFILL_TARGETS,
    _compress_content_table_batch,
)


def verify_backfill_avoids_growth_and_advances():
    assert compress_retained_text("x") == "x"
    assert all(table != "call_content" for table, _, _ in CONTENT_BACKFILL_TARGETS)
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE call_io (id TEXT PRIMARY KEY, prompt TEXT)")
    short = "x"
    large = "compressible evidence " * 200
    connection.executemany("INSERT INTO call_io VALUES (?, ?)", (("a", short), ("b", large)))
    connection.commit()
    assert _compress_content_table_batch(connection, "call_io", "id", ("prompt",), 1) == 1
    assert _compress_content_table_batch(connection, "call_io", "id", ("prompt",), 1) == 1
    assert _compress_content_table_batch(connection, "call_io", "id", ("prompt",), 1) == 0
    values = dict(connection.execute("SELECT id, prompt FROM call_io"))
    assert values["a"] == short
    assert len(values["b"].encode()) < len(large.encode())
    assert decompress_retained_text(values["b"]) == large
    print("OK compression backfill never grows values and advances")


def verify_metadata_backfill_is_bounded():
    from spendguard.store.call_corpus.content_compression_backfill import backfill_call_io_metadata_batch
    from spendguard.analyze.measurement.measurement import item_id

    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE call_io (prompt TEXT, output TEXT, system TEXT, req_schema TEXT, "
                       "prompt_item_id TEXT, prompt_length INTEGER, output_length INTEGER, "
                       "req_schema_empty INTEGER, system_empty INTEGER, legacy_flags_pending INTEGER, "
                       "truncated INTEGER, shape_complete INTEGER, intent TEXT, ts TEXT)")
    prompt = "whole prompt " * 100
    connection.executemany("INSERT INTO call_io (prompt, output, system, req_schema) VALUES (?,?,?,?)", (
        (compress_retained_text(prompt), "ok", "", '""'),
        ("another", "response", "instruction", "{}"),
    ))
    assert backfill_call_io_metadata_batch(connection, batch_rows=1) == 1
    assert connection.execute("SELECT prompt_item_id FROM call_io ORDER BY rowid DESC").fetchone()[0] is None
    assert backfill_call_io_metadata_batch(connection, batch_rows=1) == 1
    assert backfill_call_io_metadata_batch(connection, batch_rows=1) == 0
    metadata = connection.execute("SELECT prompt_item_id,prompt_length,output_length,req_schema_empty,system_empty "
                                  "FROM call_io ORDER BY rowid").fetchall()
    assert metadata == [(item_id(prompt), len(prompt), 2, 1, 1),
                        (item_id("another"), len("another"), len("response"), 0, 0)]
    print("OK call_io metadata backfill is bounded and resumable")


if __name__ == "__main__":
    verify_backfill_avoids_growth_and_advances()
    verify_metadata_backfill_is_bounded()
