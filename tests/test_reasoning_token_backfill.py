"""Exact-identity reasoning token backfill retains historical gaps."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reasoning-token-backfill-")

import sqlite3

from spendguard.store.call_corpus.reasoning_token_backfill import (
    backfill_reasoning_token_batch, maintain_reasoning_identity_index_batch,
)


def test_reasoning_backfill_dry_run_and_exact_matches():
    connection = sqlite3.connect(":memory:")
    connection.executescript("""
        CREATE TABLE calls (id TEXT PRIMARY KEY, reasoning_tokens INTEGER);
        CREATE TABLE gate_calls (call_id TEXT, reasoning_tokens INTEGER);
        INSERT INTO calls VALUES ('matched', NULL), ('existing', 8), ('ambiguous', NULL);
        INSERT INTO gate_calls VALUES ('matched', 12), (NULL, 5), ('missing', 7),
            ('existing', 9), ('ambiguous', 1), ('ambiguous', 2);
    """)
    maintain_reasoning_identity_index_batch(connection)
    estimate = backfill_reasoning_token_batch(connection)
    assert estimate == {"matched": 1, "unmatched": 2, "ambiguous": 2, "already_recorded": 1, "next_rowid": 6}
    assert connection.execute("SELECT reasoning_tokens FROM calls WHERE id='matched'").fetchone() == (None,)
    assert backfill_reasoning_token_batch(connection, apply=True) == estimate
    assert connection.execute("SELECT reasoning_tokens FROM calls WHERE id='matched'").fetchone() == (12,)
    assert connection.execute("SELECT reasoning_tokens FROM calls WHERE id='existing'").fetchone() == (8,)


if __name__ == "__main__":
    test_reasoning_backfill_dry_run_and_exact_matches()
