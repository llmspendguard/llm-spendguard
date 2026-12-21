"""Explicit, bounded exact-identity backfill of observed reasoning tokens."""
import argparse
import sqlite3
from pathlib import Path

REASONING_BACKFILL_BATCH_ROWS = 250
REASONING_IDENTITY_PROGRESS_KEY = "gate_calls"


def maintain_reasoning_identity_index_batch(connection, *, batch_rows=REASONING_BACKFILL_BATCH_ROWS):
    """Index one append-only gate telemetry batch under the background ledger owner."""
    if batch_rows <= 0:
        raise ValueError("batch_rows must be positive")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(gate_calls)")}
    if "call_id" not in columns:
        return 0
    connection.execute("CREATE TABLE IF NOT EXISTS reasoning_identity_counts "
                       "(call_id TEXT PRIMARY KEY, occurrence_count INTEGER NOT NULL)")
    connection.execute("CREATE TABLE IF NOT EXISTS reasoning_identity_progress "
                       "(source TEXT PRIMARY KEY, last_rowid INTEGER NOT NULL)")
    progress = connection.execute("SELECT last_rowid FROM reasoning_identity_progress WHERE source=?",
                                  (REASONING_IDENTITY_PROGRESS_KEY,)).fetchone()
    cursor = progress[0] if progress else 0
    rows = connection.execute("SELECT rowid, call_id FROM gate_calls WHERE rowid>? ORDER BY rowid LIMIT ?",
                              (cursor, batch_rows)).fetchall()
    for _, call_id in rows:
        if call_id is not None:
            connection.execute("INSERT INTO reasoning_identity_counts VALUES (?, 1) "
                               "ON CONFLICT(call_id) DO UPDATE SET occurrence_count=occurrence_count+1", (call_id,))
    if rows:
        cursor = rows[-1][0]
    connection.execute("INSERT INTO reasoning_identity_progress VALUES (?, ?) "
                       "ON CONFLICT(source) DO UPDATE SET last_rowid=excluded.last_rowid",
                       (REASONING_IDENTITY_PROGRESS_KEY, cursor))
    connection.commit()
    return len(rows)


def backfill_reasoning_token_batch(connection, *, after_rowid=0, batch_rows=REASONING_BACKFILL_BATCH_ROWS, apply=False):
    """Inspect one rowid-ordered batch; never infer identity from time or content.

    Duplicate identities are ambiguous even when their token counts agree. Legacy
    schemas without call_id contain only unmatched telemetry. Resume using next_rowid.
    """
    if batch_rows <= 0 or after_rowid < 0:
        raise ValueError("batch_rows must be positive and after_rowid nonnegative")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(gate_calls)")}
    identity = "call_id" if "call_id" in columns else "NULL"
    owns_transaction = not connection.in_transaction
    if owns_transaction:
        connection.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
    if identity == "call_id":
        try:
            progress = connection.execute("SELECT last_rowid FROM reasoning_identity_progress WHERE source=?",
                                          (REASONING_IDENTITY_PROGRESS_KEY,)).fetchone()
            latest = connection.execute("SELECT COALESCE(MAX(rowid), 0) FROM gate_calls").fetchone()[0]
            if not progress or progress[0] < latest:
                raise RuntimeError("reasoning identity index is not caught up")
        except sqlite3.OperationalError as error:
            if owns_transaction:
                connection.rollback()
            raise RuntimeError("reasoning identity index is not available") from error
        except RuntimeError:
            if owns_transaction:
                connection.rollback()
            raise
    rows = connection.execute(
        f"SELECT rowid, {identity}, reasoning_tokens FROM gate_calls WHERE rowid>? ORDER BY rowid LIMIT ?",
        (after_rowid, batch_rows),
    ).fetchall()
    result = dict(matched=0, unmatched=0, ambiguous=0, already_recorded=0, next_rowid=after_rowid)
    for rowid, call_id, tokens in rows:
        result["next_rowid"] = rowid
        if call_id is None or tokens is None:
            result["unmatched"] += 1
            continue
        duplicate_count = connection.execute("SELECT occurrence_count FROM reasoning_identity_counts WHERE call_id=?", (call_id,)).fetchone()
        if duplicate_count is None or duplicate_count[0] != 1:
            result["ambiguous"] += 1
            continue
        call = connection.execute("SELECT reasoning_tokens FROM calls WHERE id=?", (call_id,)).fetchone()
        if call is None:
            result["unmatched"] += 1
        elif call[0] is not None:
            result["already_recorded"] += 1
        else:
            result["matched"] += 1
            if apply:
                connection.execute("UPDATE calls SET reasoning_tokens=? WHERE id=? AND reasoning_tokens IS NULL", (tokens, call_id))
    if apply:
        connection.commit()
    elif owns_transaction:
        connection.rollback()
    return result


def reasoning_token_backfill_cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, help="ledger database to inspect")
    parser.add_argument("--after-rowid", type=int, default=0, help="resume after this gate rowid")
    parser.add_argument("--batch-rows", type=int, default=REASONING_BACKFILL_BATCH_ROWS)
    args = parser.parse_args(argv)
    uri = args.database.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        result = backfill_reasoning_token_batch(connection, after_rowid=args.after_rowid,
                                                batch_rows=args.batch_rows)
    finally:
        connection.close()
    print("estimate only: " + ", ".join(f"{k}={v}" for k, v in result.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(reasoning_token_backfill_cli())
