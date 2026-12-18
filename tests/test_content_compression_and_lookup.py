"""Phase 3: lossless compressed content, legacy reads, indexed lookup, bounded backfill."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-content-compression-and-lookup-")
import json
import os
import sys
import tempfile
import zlib


if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-content-compression-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from _script_checks import record_script_check
from spendguard import callio, config, content_retention, conv, learn
from spendguard.store.call_corpus.content_compression import decompress_retained_text, read_decoded_call_io_by_key, read_compressed_seg_record
from spendguard.store.configuration.ledger_transient_connection import open_transient_raw_ledger_connection
from _compressed_storage_inspection import compressed_storage_inspection_scope
from spendguard.content_compression_backfill import compress_retained_content_database


failures = []
repeated_text = "whole-evidence:" + ("漢字💡" * 2000)

content_retention.record_governed_call_content(
    "lookup-call", repeated_text, repeated_text, {"output": repeated_text})
retention_connection = content_retention._content_retention_db()
retained = content_retention.read_retained_call_content(retention_connection, "lookup-call")
record_script_check(
    failures,
    "call_content compressed write transparently round-trips every byte",
    json.loads(retained[0]) == repeated_text
    and json.loads(retained[1]) == repeated_text
    and json.loads(retained[2]) == {"output": repeated_text},
)
query_plan = retention_connection.execute(
    "EXPLAIN QUERY PLAN SELECT call_id FROM call_content WHERE call_id=?",
    ("lookup-call",),
).fetchall()
record_script_check(
    failures,
    "call_content natural-key lookup uses an index SEARCH",
    any("SEARCH" in row[3] and "call_id" in row[3] for row in query_plan)
    and not any("SCAN call_content" in row[3] for row in query_plan),
)

raw_connection = open_transient_raw_ledger_connection(config.db_path())
with compressed_storage_inspection_scope():
    raw_prompt = raw_connection.execute(
        "SELECT prompt_json FROM call_content WHERE call_id=?", ("lookup-call",)
    ).fetchone()[0]
raw_body = raw_connection.execute(
    f"SELECT body FROM {content_retention.CONTENT_BODY_TABLE} WHERE digest=?",
    (raw_prompt.removeprefix(content_retention.CONTENT_BODY_REFERENCE_PREFIX),),
).fetchone()[0]
record_script_check(
    failures,
    "call_content is physically compressed rather than retained as raw text",
    raw_prompt.startswith(content_retention.CONTENT_BODY_REFERENCE_PREFIX)
    and repeated_text not in raw_prompt
    and zlib.decompress(raw_body).decode("utf-8") == json.dumps(repeated_text, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    and len(raw_body) < len(zlib.decompress(raw_body)),
)
raw_connection.execute(
    "INSERT INTO call_content(id,call_id,ts,prompt_json,system_json,response_json) VALUES(?,?,?,?,?,?)",
    ("legacy-id", "legacy-call", "legacy-ts", json.dumps(repeated_text), "null", "{}"),
)
raw_connection.commit()
legacy_prompt = content_retention.read_retained_call_content(retention_connection, "legacy-call")[0]
record_script_check(failures, "legacy plaintext retained rows remain readable", json.loads(legacy_prompt) == repeated_text)

callio.record_io_sample(
    "compression-intent", "provider", "model", "compression-batch", "compression-custom",
    repeated_text, repeated_text, system=repeated_text, req_schema={"text": repeated_text},
)
callio_row = read_decoded_call_io_by_key(callio._callio_db(), "batch", "compression-batch")[:5]
callio_row = tuple(map(decompress_retained_text, callio_row[:4])) + callio_row[4:]
record_script_check(
    failures,
    "call_io stores whole compressed bodies without the former cap",
    callio_row[:3] == (repeated_text, repeated_text, repeated_text)
    and json.loads(callio_row[3]) == {"text": repeated_text}
    and callio_row[4] == 0,
)
incompressible_prompt = "".join(chr(33 + (position % 90)) for position in range(1000))
compressible_longer_prompt = "longer-but-smaller-on-disk:" + ("z" * 2000)
callio.record_io_sample(
    "growth-intent", "provider", "model", "growth-batch", "growth-custom",
    incompressible_prompt, "initial-output",
)
callio.record_io_sample(
    "growth-intent", "provider", "model", "growth-batch", "growth-custom",
    compressible_longer_prompt, "short",
)
grown_prompt, preserved_output = read_decoded_call_io_by_key(callio._callio_db(), "batch", "growth-batch")[:2]
grown_prompt, preserved_output = map(decompress_retained_text, (grown_prompt, preserved_output))
record_script_check(
    failures,
    "grow-only refill compares decoded evidence rather than compressed storage length",
    grown_prompt == compressible_longer_prompt and preserved_output == "initial-output",
)

conv._seg_put_cls(
    "compression-segment", {"project": "project", "confidence": 100},
    seg={"sid": "session", "prompt": repeated_text},
)
segment_prompt = read_compressed_seg_record(learn._insights_db(), ("compression-segment",)).fetchone()[3]
segment_prompt = decompress_retained_text(segment_prompt)
record_script_check(failures, "seg_attribution prompt round-trips whole and compressed", segment_prompt == repeated_text)
parsed_segments = conv.segment_records(({
    "type": "user", "timestamp": "2026-10-27T00:00:00+00:00",
    "message": {"role": "user", "content": repeated_text},
},), sid="compression-session")
record_script_check(
    failures,
    "conversation segmentation preserves the whole prompt before attribution storage",
    len(parsed_segments) == 1 and parsed_segments[0]["prompt"] == repeated_text,
)

first_backfill = compress_retained_content_database(config.db_path(), batch_rows=1)
second_backfill = compress_retained_content_database(config.db_path(), batch_rows=1)
record_script_check(
    failures,
    "backfill is bounded and resumable while preserving legacy content",
    "call_content" not in first_backfill and all(count <= 1 for count in first_backfill.values())
    and all(count <= 1 for count in second_backfill.values())
    and content_retention.read_retained_call_content(retention_connection, "legacy-call")[0] == json.dumps(repeated_text),
)

raw_connection.close()
retention_connection.close()
print(f"\n{'[FAIL]' if failures else 'OK'} test_content_compression_and_lookup: {len(failures)} failure(s)")
sys.exit(1 if failures else 0)
