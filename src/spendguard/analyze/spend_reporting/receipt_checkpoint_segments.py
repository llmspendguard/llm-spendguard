"""Indexed, transactional staging for background receipt materialization.

The caller limits the number and encoded size of values in each write. Generations
share a database but have independent keys and cursors; old generations can be
reclaimed separately by the background owner.
"""

import json
import sqlite3
import time
from contextlib import contextmanager


RECEIPT_CHECKPOINT_PROGRESS_INSTRUCTIONS = 500


@contextmanager
def _receipt_checkpoint_connection(path, deadline):
    connection = sqlite3.connect(path, timeout=0)
    try:
        if deadline is not None:
            connection.set_progress_handler(
                lambda: time.monotonic() >= deadline, RECEIPT_CHECKPOINT_PROGRESS_INSTRUCTIONS
            )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS receipt_checkpoint_values ("
            "generation TEXT NOT NULL, kind TEXT NOT NULL, item_key TEXT NOT NULL, "
            "value TEXT NOT NULL, PRIMARY KEY (generation, kind, item_key)) WITHOUT ROWID"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS receipt_checkpoint_cursors ("
            "generation TEXT NOT NULL, kind TEXT NOT NULL, cursor TEXT NOT NULL, "
            "PRIMARY KEY (generation, kind)) WITHOUT ROWID"
        )
        yield connection
    finally:
        connection.close()


def write_receipt_checkpoint_segment(path, generation, kind, values, cursor, *, deadline=None):
    """Atomically store one bounded batch and its per-kind resume cursor."""
    with _receipt_checkpoint_connection(path, deadline) as connection:
        with connection:
            for key, value in values.items():
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("receipt checkpoint deadline expired")
                connection.execute(
                    "INSERT OR REPLACE INTO receipt_checkpoint_values VALUES (?, ?, ?, ?)",
                    (generation, kind, key, json.dumps(value)),
                )
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("receipt checkpoint deadline expired")
            connection.execute(
                "INSERT OR REPLACE INTO receipt_checkpoint_cursors VALUES (?, ?, ?)",
                (generation, kind, json.dumps(cursor)),
            )


def read_receipt_checkpoint_cursor(path, generation, kind, *, deadline=None):
    """Read a cursor, returning None if this generation and kind have no batch."""
    with _receipt_checkpoint_connection(path, deadline) as connection:
        row = connection.execute(
            "SELECT cursor FROM receipt_checkpoint_cursors WHERE generation = ? AND kind = ?",
            (generation, kind),
        ).fetchone()
        return json.loads(row[0]) if row else None


def read_receipt_checkpoint_value(path, generation, kind, key, *, deadline=None):
    """Read one value; None indicates an absent key (values may also be null)."""
    with _receipt_checkpoint_connection(path, deadline) as connection:
        row = connection.execute(
            "SELECT value FROM receipt_checkpoint_values WHERE generation = ? AND kind = ? AND item_key = ?",
            (generation, kind, key),
        ).fetchone()
        return json.loads(row[0]) if row else None


def read_receipt_checkpoint_range(path, generation, kind, *, limit, after=None, before=None, deadline=None):
    """Read at most limit values in key order, with exclusive range endpoints."""
    if limit <= 0:
        raise ValueError("receipt checkpoint range limit must be positive")
    query = "SELECT item_key, value FROM receipt_checkpoint_values WHERE generation = ? AND kind = ?"
    parameters = [generation, kind]
    if after is not None:
        query += " AND item_key > ?"
        parameters.append(after)
    if before is not None:
        query += " AND item_key < ?"
        parameters.append(before)
    query += " ORDER BY item_key LIMIT ?"
    parameters.append(limit)
    with _receipt_checkpoint_connection(path, deadline) as connection:
        return [(key, json.loads(value)) for key, value in connection.execute(query, parameters)]
