"""Explicit, bounded exact-identity backfill of observed reasoning tokens."""
import argparse
import sqlite3
from pathlib import Path

REASONING_BACKFILL_BATCH_ROWS = 250


def backfill_reasoning_token_batch(connection, *, after_rowid=0, batch_rows=REASONING_BACKFILL_BATCH_ROWS, apply=False):
    """Inspect one rowid-ordered batch; never infer identity from time or content.

    Duplicate identities are ambiguous even when their token counts agree. Legacy
    schemas without call_id contain only unmatched telemetry. Resume using next_rowid.
    """
    if batch_rows <= 0 or after_rowid < 0:
        raise ValueError("batch_rows must be positive and after_rowid nonnegative")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(gate_calls)")}
    identity = "call_id" if "call_id" in columns else "NULL"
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
        duplicate_count = connection.execute("SELECT COUNT(*) FROM gate_calls WHERE call_id=?", (call_id,)).fetchone()[0]
        if duplicate_count != 1:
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
