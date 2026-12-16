"""Readers must decode retained text even on a default SQLite connection."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-compressed-reader-accessors-")

from contextlib import contextmanager
from unittest.mock import patch
import sqlite3

from spendguard.analyze.measurement import bakeoff, review, usage_bank
from spendguard.analyze.learning import conv
from spendguard.store.call_corpus.content_compression import (
    COMPRESSED_TEXT_PREFIX, compress_retained_text, read_decoded_call_io_by_key,
)
from spendguard.store.call_corpus.callio import _ensure_callio_schema, _IO_SNIP_DEFAULT
from spendguard.store.call_corpus.content_compression_backfill import backfill_call_io_metadata_batch


def verify_compressed_reader_accessors():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE call_io (intent, model, prompt, output, system, req_schema, "
                       "req_max_tokens, effort, out_tok, truncated, shape_complete, provider, batch, in_tok)")
    prompt, output, system = ("prompt " * 100, "output " * 100, "system " * 100)
    schema = '{"type":"object","properties":{"value":{"type":"string"}}}'
    connection.execute("INSERT INTO call_io VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("test-intent", "test-model", compress_retained_text(prompt),
                        compress_retained_text(output), compress_retained_text(system),
                        compress_retained_text(schema), 10, None, 0, 0, 1, "test-provider", "test-batch", 1))

    @contextmanager
    def raw_compressed_test_connection(*args):
        yield connection

    with patch.object(bakeoff.config, "ledger_op", raw_compressed_test_connection):
        assert bakeoff._sample_prompts("test-intent", 1) == [prompt]
        task = bakeoff._sample_prompts("test-intent", 1, include_shape=True)[0]
        assert task["prompt"] == prompt and task["system"] == system
        assert task["schema"]["type"] == "object"
        with patch.object(review._execution_accessors, "resolve__count_tokens", side_effect=lambda value, model: len(value)):
            result = review._token_ratio("test-intent", "test-model")
        assert result["prompt"] == prompt and result["output"] == output
        with patch.object(usage_bank, "_usage_path", return_value=usage_bank.PATH_CHAT), \
                patch.object(usage_bank, "scrub_usage_bank_value", side_effect=lambda value, intent: value):
            sample = usage_bank.read_complete_usage_bank_samples()[0]
        assert (sample.prompt, sample.output, sample.system) == (prompt, output, system)

    connection.execute("CREATE TABLE seg_attribution (seg_id, sid, cwd, prompt, project, org, team, "
                       "confidence, source, model, ts, determination)")
    connection.execute("INSERT INTO seg_attribution VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("segment", "session", "cwd", compress_retained_text(prompt), None, None,
                        None, None, None, None, None, None))
    from spendguard.analyze.learning import learn
    with patch.object(learn, "insights_ledger_op", raw_compressed_test_connection):
        assert conv.seg_record("segment")["prompt"] == prompt
    connection.close()


def verify_call_io_key_reader_decodes_and_validates():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE call_io (batch, custom_id, intent, prompt, output, system, req_schema, "
                       "truncated, req_max_tokens, shape_complete, effort, source)")
    compressed_fields = tuple(value * 100 for value in ("prompt ", "output ", "system ", "schema "))
    encoded_fields = tuple(map(compress_retained_text, compressed_fields))
    assert all(value.startswith(COMPRESSED_TEXT_PREFIX) for value in encoded_fields)
    plaintext_fields = ("prompt", "output", None, "schema")
    metadata = (0, 123, 1, "high", "test")
    connection.executemany("INSERT INTO call_io VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", [
        ("compressed-batch", "compressed-id", "compressed-intent",
         *encoded_fields, *metadata),
        ("plain-batch", "plain-id", "plain-intent", *plaintext_fields, *metadata),
    ])
    for key, value in (("batch", "compressed-batch"), ("custom_id", "compressed-id"),
                       ("intent", "compressed-intent")):
        assert read_decoded_call_io_by_key(connection, key, value) == compressed_fields + metadata
    assert read_decoded_call_io_by_key(connection, "batch", "plain-batch") == plaintext_fields + metadata
    assert read_decoded_call_io_by_key(connection, "batch", "missing") is None
    try:
        read_decoded_call_io_by_key(connection, "prompt", "prompt")
    except ValueError:
        pass
    else:
        raise AssertionError("unsupported lookup key was accepted")
    connection.close()


def verify_legacy_compressed_flags_resume():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE call_io (id TEXT PRIMARY KEY, ts TEXT, intent TEXT, model TEXT, "
                       "batch TEXT, custom_id TEXT, prompt TEXT, output TEXT)")
    connection.executemany("INSERT INTO call_io VALUES (?,?,?,?,?,?,?,?)", [
        ("cut", "", "", "", "first", "first", compress_retained_text("x" * _IO_SNIP_DEFAULT), ""),
        ("whole", "", "", "", "second", "second", compress_retained_text("x" * (_IO_SNIP_DEFAULT + 1)), ""),
    ])
    _ensure_callio_schema(connection)
    indexes = {row[1] for row in connection.execute("PRAGMA index_list(call_io)")}
    assert "idx_io_ts" not in indexes and "idx_io_intent_item" not in indexes
    assert connection.execute("SELECT truncated,shape_complete FROM call_io ORDER BY rowid").fetchall() == [(1, 0), (1, 0)]
    assert backfill_call_io_metadata_batch(connection, batch_rows=1) == 1
    indexes = {row[1] for row in connection.execute("PRAGMA index_list(call_io)")}
    assert {"idx_io_ts", "idx_io_intent_item"}.issubset(indexes)
    assert connection.execute("SELECT truncated,shape_complete FROM call_io ORDER BY rowid").fetchall() == [(1, 1), (1, 0)]
    assert backfill_call_io_metadata_batch(connection, batch_rows=1) == 1
    assert connection.execute("SELECT truncated,shape_complete FROM call_io ORDER BY rowid").fetchall() == [(1, 1), (0, 1)]
    assert backfill_call_io_metadata_batch(connection, batch_rows=1) == 0
    connection.close()


if __name__ == "__main__":
    verify_compressed_reader_accessors()
    verify_call_io_key_reader_decodes_and_validates()
    verify_legacy_compressed_flags_resume()
    print("OK compressed readers decode with default SQLite text handling")
