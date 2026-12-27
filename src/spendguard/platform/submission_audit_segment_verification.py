"""Verify packed submission segments before indexing and source removal."""
import base64
from contextlib import closing
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import uuid

from spendguard.platform.gate_audit_segment_index import gate_audit_lock
from spendguard.platform.submission_audit_legacy_archive import lookup_legacy_submission_audits
from spendguard.platform.submission_audit_record_encoding import (
    SUBMISSION_PACK_ACTIVE, SUBMISSION_PACK_INDEX, SUBMISSION_PACK_SEGMENT_BYTES, _submission_pack_index_line,
)
from spendguard.store.configuration import publish_verified_gzip_segment, sync_published_directory


def verify_submission_pack_segment(target, selected, connection, segment):
    """Verify every saved line before recording its location in the index."""
    with gzip.open(target, "rb") as stream:
        verified = stream.readlines()
    if len(verified) != len(selected):
        raise OSError("submission audit segment record count mismatch")
    for ordinal, (item, line) in enumerate(zip(selected, verified)):
        if line != item[3]:
            raise OSError("submission audit segment source mismatch")
        _submission_pack_index_line(connection, line, segment, ordinal)


def lookup_packed_submission_audits(home, *, batch_id=None, jsonl_name=None):
    """Read indexed records by batch identifier or JSONL name."""
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY
    if batch_id is None and jsonl_name is None:
        raise ValueError("a batch id or JSONL name is required")
    directory = Path(home) / SUBMISSION_AUDIT_DIRECTORY
    index = directory / SUBMISSION_PACK_INDEX
    if not index.exists():
        raise RuntimeError("submission audit index incomplete; background rebuild required")
    # A SQLite connection context does not close its handle after the lookup.
    with gate_audit_lock(index), closing(sqlite3.connect(index)) as connection:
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
        return result + lookup_legacy_submission_audits(directory, batch_id=batch_id, jsonl_name=jsonl_name)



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
