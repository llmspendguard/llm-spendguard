"""Reasoning backfill requires a complete, bounded identity index."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reasoning-identity-")

import sqlite3

from spendguard.store.call_corpus.reasoning_token_backfill import (
    backfill_reasoning_token_batch,
    maintain_reasoning_identity_index_batch,
)


def test_reasoning_identity_index_is_bounded_and_tracks_new_rows():
    connection = sqlite3.connect(":memory:")
    connection.executescript("""
        CREATE TABLE calls (id TEXT PRIMARY KEY, reasoning_tokens INTEGER);
        CREATE TABLE gate_calls (call_id TEXT, reasoning_tokens INTEGER);
        INSERT INTO calls VALUES ('first', NULL), ('second', NULL);
        INSERT INTO gate_calls VALUES ('first', 3), ('second', 4), ('first', 5);
    """)
    assert maintain_reasoning_identity_index_batch(connection, batch_rows=2) == 2
    try:
        backfill_reasoning_token_batch(connection, apply=True)
    except RuntimeError:
        pass
    else:
        raise AssertionError("incomplete identity index must not authorize backfill")
    assert maintain_reasoning_identity_index_batch(connection, batch_rows=2) == 1
    result = backfill_reasoning_token_batch(connection, apply=True)
    assert (result["ambiguous"], result["matched"]) == (2, 1)
    connection.execute("INSERT INTO gate_calls VALUES ('second', 8)")
    connection.commit()
    try:
        backfill_reasoning_token_batch(connection)
    except RuntimeError:
        pass
    else:
        raise AssertionError("new gate rows must invalidate the index watermark")
    assert maintain_reasoning_identity_index_batch(connection, batch_rows=2) == 1
    assert backfill_reasoning_token_batch(connection)["ambiguous"] == 4


if __name__ == "__main__":
    test_reasoning_identity_index_is_bounded_and_tracks_new_rows()
