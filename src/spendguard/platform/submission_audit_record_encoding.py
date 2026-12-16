"""Encode and index retained submission audit records."""
import base64
import hashlib
import json
import sqlite3
from pathlib import Path
import time


SUBMISSION_PACK_SEGMENT_BYTES = 1024 * 1024
SUBMISSION_PACK_ACTIVE = "active.jsonl.gz"
SUBMISSION_PACK_INDEX = "submission-audit-segments.sqlite3"
GATE_AUDIT_MIGRATION_BATCH = 1000


def _submission_pack_line(name, source_bytes, mtime_ns, *, legacy=False):
    try:
        record = json.loads(source_bytes)
        if not isinstance(record, dict):
            raise ValueError("expected JSON object")
        error = None
    except (ValueError, UnicodeError) as exc:
        record, error = {}, str(exc)
    key = name + ":" + hashlib.sha256(source_bytes).hexdigest() if legacy else name
    value = {"name": name, "key": key, "mtime_ns": mtime_ns, "source_b64": base64.b64encode(source_bytes).decode("ascii"),
             "sha256": hashlib.sha256(source_bytes).hexdigest(), "record": record, "error": error,
             "packed_at_ns": time.time_ns()}
    return (json.dumps(value, separators=(",", ":"), ensure_ascii=True) + "\n").encode()


def _submission_pack_index_line(connection, line, segment, ordinal):
    envelope = json.loads(line)
    source = base64.b64decode(envelope["source_b64"], validate=True)
    if hashlib.sha256(source).hexdigest() != envelope["sha256"]:
        raise OSError("submission audit source hash mismatch")
    record = envelope["record"]
    batch = str(record["batch_id"]) if record.get("batch_id") is not None else None
    jsonl = str(record["jsonl"]) if record.get("jsonl") is not None else None
    connection.execute("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                       "ON CONFLICT(source) DO UPDATE SET batch_id=excluded.batch_id, jsonl=excluded.jsonl, "
                       "jsonl_basename=excluded.jsonl_basename, segment=excluded.segment, ordinal=excluded.ordinal, "
                       "error=excluded.error, packed_at_ns=excluded.packed_at_ns "
                       "WHERE excluded.packed_at_ns >= records.packed_at_ns",
                       (envelope.get("key", envelope["name"]), batch, jsonl, Path(jsonl).name if jsonl else None,
                        segment, ordinal, envelope["error"], envelope["packed_at_ns"]))



SUBMISSION_PACK_BUILDING = SUBMISSION_PACK_INDEX + ".building"
SUBMISSION_PACK_REQUIRED = SUBMISSION_PACK_INDEX + ".required"


def _submission_pack_connect(directory, *, building=False):
    connection = sqlite3.connect(directory / (SUBMISSION_PACK_BUILDING if building else SUBMISSION_PACK_INDEX))
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS records (
            source TEXT PRIMARY KEY, batch_id TEXT, jsonl TEXT, jsonl_basename TEXT,
            segment TEXT NOT NULL, ordinal INTEGER NOT NULL, error TEXT, packed_at_ns INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rebuild_segments (segment TEXT PRIMARY KEY);
        CREATE INDEX IF NOT EXISTS records_error ON records(error);
        CREATE INDEX IF NOT EXISTS records_batch ON records(batch_id);
        CREATE INDEX IF NOT EXISTS records_jsonl ON records(jsonl);
        CREATE INDEX IF NOT EXISTS records_basename ON records(jsonl_basename);
        CREATE TABLE IF NOT EXISTS active (bytes INTEGER NOT NULL, raw_bytes INTEGER NOT NULL,
                                           records INTEGER NOT NULL);
        INSERT INTO active SELECT 0, 0, 0 WHERE NOT EXISTS (SELECT 1 FROM active);
        CREATE TABLE IF NOT EXISTS progress (cursor TEXT NOT NULL);
        INSERT INTO progress SELECT '' WHERE NOT EXISTS (SELECT 1 FROM progress);
    """)
    return connection

