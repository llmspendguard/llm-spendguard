"""Compressed samples stay readable and intent lookups retain their index."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-compressed-intent-query-regression-")

import contextlib
import sqlite3
from unittest.mock import patch

from spendguard.analyze.measurement import cachetest, experiment
from spendguard.store.call_corpus.content_compression import compress_retained_text


def verify_compressed_intent_queries():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE call_io(intent TEXT, model TEXT, prompt TEXT, output TEXT)")
    db.execute("CREATE INDEX idx_io_im ON call_io(intent, model)")
    for intent in (None, "(none)", "other"):
        db.execute("INSERT INTO call_io VALUES (?, ?, ?, ?)",
                   (intent, "model", compress_retained_text("shared prefix one"),
                    compress_retained_text("answer")))
    statements = []
    db.set_trace_callback(statements.append)

    @contextlib.contextmanager
    def isolated_intent_ledger(*args, **kwargs):
        yield db

    with patch.object(experiment.config, "ledger_op", isolated_intent_ledger):
        assert experiment._base_model("(none)") == "model"
        samples = experiment._samples("(none)", "model", 5)
        assert len(samples) == 2 and all(row[:2] == ("shared prefix one", "answer") for row in samples)
        prefix, users = cachetest._system_and_users_from_intent("(none)", 2)
        assert prefix == "shared prefix one" and len(users) == 2
    assert all("COALESCE(intent" not in statement for statement in statements)
    for statement in list(statements):
        if statement.startswith("SELECT"):
            plan = db.execute("EXPLAIN QUERY PLAN " + statement).fetchall()
            assert any("idx_io_im" in item[3] for item in plan), plan
    db.close()


if __name__ == "__main__":
    verify_compressed_intent_queries()
    print("compressed intent query regression: PASS")
