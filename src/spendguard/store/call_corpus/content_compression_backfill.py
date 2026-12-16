"""Resumable, bounded-memory compression backfill for local retained content."""
from spendguard.store.call_corpus.content_compression import read_compressed_backfill_call_io_metadata_batch, read_compressed_backfill_table_batch

from ...capability_cli_parsing import add_registered_cli_argument
import argparse

from ... import config
from .content_compression import (COMPRESSED_TEXT_COLUMNS, compress_retained_text,
                                  decompress_retained_text)


CONTENT_BACKFILL_BATCH_ROWS = 250
CONTENT_BACKFILL_TARGETS = (
    ("call_io", "id", COMPRESSED_TEXT_COLUMNS["call_io"]),
    ("seg_attribution", "seg_id", COMPRESSED_TEXT_COLUMNS["seg_attribution"]),
)
CONTENT_BACKFILL_PROGRESS_TABLE = "content_compression_progress"
CALL_IO_METADATA_PROGRESS_KEY = "call_io_metadata_with_legacy_flags"
CALL_IO_METADATA_COLUMNS = frozenset(("prompt_item_id", "prompt_length", "output_length",
                                      "req_schema_empty", "system_empty", "legacy_flags_pending"))


def backfill_call_io_metadata_batch(connection, *, batch_rows=CONTENT_BACKFILL_BATCH_ROWS):
    """Populate metadata on at most one rowid-ordered batch, without reading on request paths."""
    if batch_rows <= 0:
        raise ValueError("metadata backfill batch_rows must be positive")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(call_io)")}
    if not CALL_IO_METADATA_COLUMNS.issubset(columns):
        return 0
    # Index builds may scan the ledger, so they belong to this background owner.
    connection.execute("CREATE INDEX IF NOT EXISTS idx_io_ts ON call_io(ts)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_io_intent_item ON call_io(intent, prompt_item_id)")
    from ...analyze.measurement import item_id
    from .callio import CALL_IO_LEGACY_SHAPE_PENDING, CALL_IO_LEGACY_TRUNCATED_PENDING, _IO_SNIP_DEFAULT

    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {CONTENT_BACKFILL_PROGRESS_TABLE} "
        "(table_name TEXT PRIMARY KEY, last_rowid INTEGER NOT NULL)"
    )
    cursor = connection.execute(
        f"SELECT last_rowid FROM {CONTENT_BACKFILL_PROGRESS_TABLE} WHERE table_name=?",
        (CALL_IO_METADATA_PROGRESS_KEY,),
    ).fetchone()
    rowid_filter = "WHERE rowid>? " if cursor else ""
    parameters = (cursor[0], batch_rows) if cursor else (batch_rows,)
    rows = read_compressed_backfill_call_io_metadata_batch(connection, parameters, rowid_filter).fetchall()
    for rowid, prompt, output, system, schema, pending in rows:
        prompt, output, system, schema = map(decompress_retained_text, (prompt, output, system, schema))
        connection.execute(
            "UPDATE call_io SET prompt_item_id=COALESCE(prompt_item_id,?), "
            "prompt_length=COALESCE(prompt_length,?), output_length=COALESCE(output_length,?), "
            "req_schema_empty=COALESCE(req_schema_empty,?), system_empty=COALESCE(system_empty,?), "
            "truncated=CASE WHEN ? THEN ? ELSE truncated END, "
            "shape_complete=CASE WHEN ? THEN ? ELSE shape_complete END, legacy_flags_pending=0 WHERE rowid=?",
            (item_id(prompt) if prompt else None, len(prompt or ""), len(output or ""),
             int(schema in (None, "", '\"\"')), int(system in (None, "")),
             bool((pending or 0) & CALL_IO_LEGACY_TRUNCATED_PENDING),
             int(len(prompt or "") == _IO_SNIP_DEFAULT or len(output or "") == _IO_SNIP_DEFAULT),
             bool((pending or 0) & CALL_IO_LEGACY_SHAPE_PENDING),
             int(system in (None, "") and schema in (None, "")), rowid),
        )
    if rows:
        connection.execute(
            f"INSERT INTO {CONTENT_BACKFILL_PROGRESS_TABLE} (table_name,last_rowid) VALUES (?,?) "
            "ON CONFLICT(table_name) DO UPDATE SET last_rowid=excluded.last_rowid",
            (CALL_IO_METADATA_PROGRESS_KEY, rows[-1][0]),
        )
    connection.commit()
    return len(rows)


def _compress_content_table_batch(connection, table_name, key_column, content_columns, batch_rows):
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {CONTENT_BACKFILL_PROGRESS_TABLE} "
        "(table_name TEXT PRIMARY KEY, last_rowid INTEGER NOT NULL)"
    )
    cursor = connection.execute(
        f"SELECT last_rowid FROM {CONTENT_BACKFILL_PROGRESS_TABLE} WHERE table_name=?",
        (table_name,),
    ).fetchone()
    rowid_filter = "WHERE rowid>? " if cursor else ""
    parameters = (cursor[0], batch_rows) if cursor else (batch_rows,)
    rows = read_compressed_backfill_table_batch(connection, parameters, rowid_filter, table_name, content_columns).fetchall()
    assignments = ",".join(f"{column}=?" for column in content_columns)
    for row in rows:
        compressed = tuple(compress_retained_text(value) for value in row[1:])
        if compressed != tuple(row[1:]):
            connection.execute(
                f"UPDATE {table_name} SET {assignments} WHERE rowid=?",
                compressed + (row[0],),
            )
    if rows:
        connection.execute(
            f"INSERT INTO {CONTENT_BACKFILL_PROGRESS_TABLE} (table_name,last_rowid) VALUES (?,?) "
            "ON CONFLICT(table_name) DO UPDATE SET last_rowid=excluded.last_rowid",
            (table_name, rows[-1][0]),
        )
    connection.commit()
    return len(rows)


def compress_retained_content_database(database_path=None, *, batch_rows=CONTENT_BACKFILL_BATCH_ROWS):
    """Compress one bounded batch per table; rerun until every returned count is zero."""
    if batch_rows <= 0:
        raise ValueError("content backfill batch_rows must be positive")
    connection = config.open_ledger_maintenance_connection(
        database_path or config.db_path(), read_only=False)
    try:
        present_tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        return {
            table_name: _compress_content_table_batch(
                connection, table_name, key_column, content_columns, batch_rows)
            for table_name, key_column, content_columns in CONTENT_BACKFILL_TARGETS
            if table_name in present_tables
        }
    finally:
        connection.close()


def content_compression_backfill_cli(argv=None):
    parser = argparse.ArgumentParser(prog="spendguard compress-content")
    add_registered_cli_argument(parser, 'compress-content/content_compression_backfill.content_compression_backfill_cli/parser/--run')
    add_registered_cli_argument(parser, 'compress-content/content_compression_backfill.content_compression_backfill_cli/parser/--batch-rows', type=int, default=CONTENT_BACKFILL_BATCH_ROWS)
    arguments = parser.parse_args(argv)
    if not arguments.run:
        print("estimate only: no rows changed; pass --run to compress one bounded batch per table")
        return 0
    counts = compress_retained_content_database(batch_rows=arguments.batch_rows)
    print("scanned rows: " + ", ".join(f"{table}={count}" for table, count in sorted(counts.items())))
    return 0
