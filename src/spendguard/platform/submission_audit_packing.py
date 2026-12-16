"""Durable, indexed segments for retained batch submission audits."""
import base64
import gzip
import hashlib
import heapq
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from spendguard.platform.gate_audit_segment_index import gate_audit_lock
from spendguard.store.configuration import publish_verified_gzip_segment, sync_published_directory

SUBMISSION_PACK_SEGMENT_BYTES = 1024 * 1024
SUBMISSION_PACK_INDEX = "submission-audit-segments.sqlite3"
SUBMISSION_PACK_ACTIVE = "active.jsonl.gz"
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


def _submission_pack_recover_active(directory, connection):
    path = directory / SUBMISSION_PACK_ACTIVE
    committed, raw_bytes, count = connection.execute("SELECT bytes, raw_bytes, records FROM active").fetchone()
    if path.exists():
        size = path.stat().st_size
        if size < committed:
            raise OSError("submission audit active segment shorter than committed index")
        if size > committed:
            with path.open("r+b") as stream:
                stream.truncate(committed)
                stream.flush()
                os.fsync(stream.fileno())
    elif committed:
        raise OSError("submission audit active segment missing")
    return path, committed, raw_bytes, count


def _submission_pack_require_index(directory):
    index = directory / SUBMISSION_PACK_INDEX
    if (directory / SUBMISSION_PACK_BUILDING).exists():
        raise RuntimeError("submission audit index rebuild in progress")
    if (directory / SUBMISSION_PACK_REQUIRED).exists() and not index.exists():
        raise RuntimeError("submission audit index incomplete; background rebuild required")
    if not index.exists():
        with _submission_pack_connect(directory):
            pass
    marker = directory / SUBMISSION_PACK_REQUIRED
    if not marker.exists():
        with marker.open("wb") as stream:
            stream.flush()
            os.fsync(stream.fileno())
        sync_published_directory(directory)


def append_packed_submission_audit(audit_path, record):
    """Append a submission record, preserving prior events and indexing the newest."""
    audit_path = Path(audit_path)
    directory = audit_path.parent
    directory.mkdir(parents=True, exist_ok=True)
    source_bytes = json.dumps(record, separators=(",", ":"), ensure_ascii=True).encode()
    line = _submission_pack_line(audit_path.name, source_bytes, time.time_ns())
    if len(line) > SUBMISSION_PACK_SEGMENT_BYTES:
        raise ValueError("submission audit record exceeds segment bound")
    with gate_audit_lock(directory / SUBMISSION_PACK_INDEX):
        _submission_pack_require_index(directory)
        with _submission_pack_connect(directory) as connection:
            _append_submission_pack_locked(directory, connection, line)
    return directory / SUBMISSION_PACK_ACTIVE


def _append_submission_pack_locked(directory, connection, line):
        path, committed, raw_bytes, count = _submission_pack_recover_active(directory, connection)
        if raw_bytes and raw_bytes + len(line) > SUBMISSION_PACK_SEGMENT_BYTES:
            # A unique segment is published and verified before the active file is reset.
            segment = "segment-" + uuid.uuid4().hex + ".jsonl.gz"
            with gzip.open(path, "rb") as stream:
                old_payload = stream.read()
            publish_verified_gzip_segment(directory / segment, old_payload)
            connection.execute("UPDATE records SET segment=? WHERE segment=?", (segment, SUBMISSION_PACK_ACTIVE))
            connection.execute("UPDATE active SET bytes=0, raw_bytes=0, records=0")
            connection.commit()
            path.unlink()
            sync_published_directory(directory)
            committed, raw_bytes, count = 0, 0, 0
        compressed = gzip.compress(line)
        with path.open("ab") as stream:
            stream.write(compressed)
            stream.flush()
            os.fsync(stream.fileno())
        sync_published_directory(directory)
        with path.open("rb") as stream:
            stream.seek(committed)
            if gzip.decompress(stream.read()) != line:
                raise OSError("submission audit active append verification failed")
        _submission_pack_index_line(connection, line, SUBMISSION_PACK_ACTIVE, count)
        connection.execute("UPDATE active SET bytes=?, raw_bytes=?, records=?",
                           (committed + len(compressed), raw_bytes + len(line), count + 1))


def pack_legacy_submission_audit_batch(home, batch_size):
    """Pack bounded source records; retain every source until its segment is verified and indexed."""
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY, SUBMISSION_AUDIT_SUFFIX
    home = Path(home)
    directory = home / SUBMISSION_AUDIT_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    with gate_audit_lock(directory / SUBMISSION_PACK_INDEX):
        _submission_pack_require_index(directory)
        with _submission_pack_connect(directory) as connection:
            return _pack_submission_sources_locked(home, directory, connection, batch_size, SUBMISSION_AUDIT_SUFFIX)


def _pack_submission_sources_locked(home, directory, connection, batch_size, suffix):
        selected, total = [], 0
        cursor = connection.execute("SELECT cursor FROM progress").fetchone()[0]
        candidates = []
        for source_directory in (home, directory):
            with os.scandir(source_directory) as entries:
                candidates.extend((str(Path(entry.path).relative_to(home)), entry.path)
                                  for entry in entries
                                  if entry.name.endswith(suffix)
                                  and entry.is_file(follow_symlinks=False)
                                  and str(Path(entry.path).relative_to(home)) > cursor)
        for name, source_path in heapq.nsmallest(batch_size, candidates):
            path = Path(source_path)
            stat = path.stat()
            source = path.read_bytes()
            line = _submission_pack_line(name, source, stat.st_mtime_ns, legacy=True)
            if len(line) > SUBMISSION_PACK_SEGMENT_BYTES:
                raise ValueError(f"submission audit record exceeds segment bound: {path}")
            if selected and total + len(line) > SUBMISSION_PACK_SEGMENT_BYTES:
                break
            selected.append((path, stat.st_mtime_ns, source, line, name))
            total += len(line)
        if not selected:
            connection.execute("UPDATE progress SET cursor=''")
            return 0
        payload = b"".join(item[3] for item in selected)
        digest = hashlib.sha256(payload).hexdigest()
        segment = "segment-" + digest + ".jsonl.gz"
        target = directory / segment
        publish_verified_gzip_segment(target, payload)
        with gzip.open(target, "rb") as stream:
            verified = stream.readlines()
        if len(verified) != len(selected):
            raise OSError("submission audit segment record count mismatch")
        for ordinal, (item, line) in enumerate(zip(selected, verified)):
            if line != item[3]:
                raise OSError("submission audit segment source mismatch")
            _submission_pack_index_line(connection, line, segment, ordinal)
        connection.commit()
        for path, mtime_ns, source, _line, _name in selected:
            if path.stat().st_mtime_ns != mtime_ns or path.read_bytes() != source:
                raise OSError(f"submission audit source changed before deletion: {path}")
            path.unlink()
        sync_published_directory(home)
        sync_published_directory(directory)
        connection.execute("UPDATE progress SET cursor=?", (selected[-1][4],))
        return len(selected)


def lookup_packed_submission_audits(home, *, batch_id=None, jsonl_name=None):
    """Read indexed records by batch identifier or JSONL name."""
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY
    if batch_id is None and jsonl_name is None:
        raise ValueError("a batch id or JSONL name is required")
    directory = Path(home) / SUBMISSION_AUDIT_DIRECTORY
    index = directory / SUBMISSION_PACK_INDEX
    if not index.exists():
        raise RuntimeError("submission audit index incomplete; background rebuild required")
    with gate_audit_lock(index), sqlite3.connect(index) as connection:
        errors = connection.execute("SELECT source, error FROM records WHERE error IS NOT NULL").fetchall()
        if errors:
            raise ValueError(f"submission audit index incomplete: {errors[0][0]}: {errors[0][1]}")
        query, params = "SELECT segment, ordinal FROM records WHERE 1=1", []
        if batch_id is not None:
            query += " AND batch_id=?"
            params.append(str(batch_id))
        if jsonl_name is not None:
            query += " AND (jsonl=? OR jsonl_basename=?)"
            params.extend((str(jsonl_name), str(jsonl_name)))
        rows = connection.execute(query, params).fetchall()
        result = []
        for segment, ordinal in rows:
            with gzip.open(directory / segment, "rb") as stream:
                for position, line in enumerate(stream):
                    if position == ordinal:
                        envelope = json.loads(line)
                        source = base64.b64decode(envelope["source_b64"], validate=True)
                        if hashlib.sha256(source).hexdigest() != envelope["sha256"]:
                            raise OSError("submission audit source hash mismatch")
                        result.append(envelope["record"])
                        break
                else:
                    raise OSError("indexed submission audit ordinal is missing")
        return result


def maintain_packed_submission_audit_index(home):
    """Rebuild one immutable segment per owner pass when the index is absent or corrupt."""
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY
    directory = Path(home) / SUBMISSION_AUDIT_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    index = directory / SUBMISSION_PACK_INDEX
    building = directory / SUBMISSION_PACK_BUILDING
    with gate_audit_lock(index):
        if not building.exists() and index.exists():
            try:
                with sqlite3.connect(f"file:{index}?mode=ro", uri=True) as connection:
                    if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError("index integrity check failed")
                    connection.execute("SELECT source, segment, ordinal FROM records LIMIT 1").fetchall()
                return {"complete": True, "indexed": 0}
            except sqlite3.DatabaseError:
                pass
        with _submission_pack_connect(directory, building=True) as connection:
            indexed = {row[0] for row in connection.execute("SELECT segment FROM rebuild_segments")}
            pending = sorted(path for path in directory.glob("segment-*.jsonl.gz") if path.name not in indexed)
            if not pending and SUBMISSION_PACK_ACTIVE not in indexed and (directory / SUBMISSION_PACK_ACTIVE).exists():
                pending = [directory / SUBMISSION_PACK_ACTIVE]
            if pending:
                segment = pending[0]
                total = 0
                with gzip.open(segment, "rb") as stream:
                    for ordinal, line in enumerate(stream):
                        total += len(line)
                        if total > SUBMISSION_PACK_SEGMENT_BYTES:
                            raise OSError("submission audit segment exceeds bound")
                        _submission_pack_index_line(connection, line, segment.name, ordinal)
                if segment.name == SUBMISSION_PACK_ACTIVE:
                    connection.execute("UPDATE active SET bytes=?, raw_bytes=?, records=?",
                                       (segment.stat().st_size, total, ordinal + 1 if total else 0))
                connection.execute("INSERT INTO rebuild_segments VALUES (?)", (segment.name,))
                return {"complete": False, "indexed": 1}
        os.replace(building, index)
        marker = directory / SUBMISSION_PACK_REQUIRED
        with marker.open("ab") as stream:
            stream.flush()
            os.fsync(stream.fileno())
        sync_published_directory(directory)
        return {"complete": True, "indexed": 0}
