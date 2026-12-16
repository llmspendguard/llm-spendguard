"""Recovery stores a searchable prompt identity and uses indexed time bounds."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-indexed-compressed-recovery-")

from spendguard import callio, measurement
import sys


def verify_callio_timestamp_index(run_background=True):
    connection = callio._callio_db()
    callio._ensure_callio_schema(connection)
    if run_background:
        from spendguard.store.call_corpus.content_compression_backfill import backfill_call_io_metadata_batch

        backfill_call_io_metadata_batch(connection)
    time_plan = connection.execute(
        "EXPLAIN QUERY PLAN SELECT id FROM call_io WHERE ts>=?", ("2000",)
    ).fetchall()
    assert any("idx_io_ts" in item[3] for item in time_plan), time_plan


def verify_indexed_compressed_recovery():
    intent = "indexed-recovery-intent"
    prompt = "compressible evidence " * 100
    callio.record_io_sample(intent, "provider", "model", "batch", "sample", prompt, "answer")
    connection = callio._callio_db()
    expected_id = measurement.item_id(prompt)
    stored_id, stored_length = connection.execute(
        "SELECT prompt_item_id, prompt_length FROM call_io WHERE intent=?", (intent,)
    ).fetchone()
    assert (stored_id, stored_length) == (expected_id, len(prompt))
    lookup_plan = connection.execute(
        "EXPLAIN QUERY PLAN SELECT prompt FROM call_io WHERE intent IS ? AND prompt_item_id=?",
        (intent, expected_id),
    ).fetchall()
    assert any("idx_io_intent_item" in item[3] and "prompt_item_id" in item[3] for item in lookup_plan), lookup_plan
    assert measurement._recover_sample(intent, [expected_id, "missing", expected_id]) == (
        [prompt, prompt], ["missing"]
    )
    longer = prompt + "additional evidence"
    callio.record_io_sample(intent, "provider", "model", "batch", "sample", longer, "answer")
    connection = callio._callio_db()
    assert connection.execute("SELECT prompt_item_id, prompt_length FROM call_io WHERE intent=?", (intent,)).fetchone() == (
        measurement.item_id(longer), len(longer)
    )
    connection.execute("DROP INDEX idx_io_intent_item")
    connection.commit()
    try:
        measurement._recover_sample(intent, [expected_id])
    except RuntimeError as error:
        assert "index maintenance" in str(error)
    else:
        raise AssertionError("missing search index must report pending maintenance")
    from spendguard.store.call_corpus.content_compression_backfill import backfill_call_io_metadata_batch

    connection = callio._callio_db()
    backfill_call_io_metadata_batch(connection)
    connection.execute("UPDATE call_io SET prompt_item_id=NULL, prompt_length=NULL WHERE intent=?", (intent,))
    connection.commit()
    try:
        measurement._recover_sample(intent, [expected_id])
    except RuntimeError as error:
        assert "metadata backfill" in str(error)
    else:
        raise AssertionError("legacy rows must report pending metadata backfill")
    print("indexed compressed recovery: PASS")


if __name__ == "__main__":
    if "--legacy-time-only" in sys.argv:
        verify_callio_timestamp_index(run_background=False)
    else:
        verify_callio_timestamp_index()
        verify_indexed_compressed_recovery()
