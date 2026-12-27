"""Durable, indexed segments for retained batch submission audits."""
from contextlib import closing
import hashlib
import heapq
import json
import os
from pathlib import Path
import time

from spendguard.platform.gate_audit_segment_index import gate_audit_lock
from spendguard.platform.platform_accessors import sqlite_file_times
from spendguard.platform.submission_audit_record_encoding import (
    SUBMISSION_PACK_ACTIVE, SUBMISSION_PACK_INDEX, SUBMISSION_PACK_SEGMENT_BYTES,
    SUBMISSION_PACK_BUILDING, SUBMISSION_PACK_REQUIRED, _submission_pack_connect,
    _submission_pack_line,
)
from spendguard.platform.submission_audit_segment_verification import (
    _append_submission_pack_locked, verify_submission_pack_segment,
)
from spendguard.store.configuration import publish_verified_gzip_segment, sync_published_directory


def _submission_pack_require_index(directory):
    index = directory / SUBMISSION_PACK_INDEX
    if (directory / SUBMISSION_PACK_BUILDING).exists():
        raise RuntimeError("submission audit index rebuild in progress")
    if (directory / SUBMISSION_PACK_REQUIRED).exists() and not index.exists():
        raise RuntimeError("submission audit index incomplete; background rebuild required")
    if not index.exists():
        _submission_pack_connect(directory).close()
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
        with closing(_submission_pack_connect(directory)) as connection, connection:
            _append_submission_pack_locked(directory, connection, line)
    return directory / SUBMISSION_PACK_ACTIVE


def pack_legacy_submission_audit_batch(home, batch_size):
    """Pack bounded source records; retain every source until its segment is verified and indexed."""
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY, SUBMISSION_AUDIT_SUFFIX
    home = Path(home)
    directory = home / SUBMISSION_AUDIT_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    with gate_audit_lock(directory / SUBMISSION_PACK_INDEX):
        _submission_pack_require_index(directory)
        with closing(_submission_pack_connect(directory)) as connection, connection:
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
            if sqlite_file_times(stat) is None:
                raise OSError(f"submission audit times outside SQLite range: {path}")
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
        verify_submission_pack_segment(target, selected, connection, segment)
        connection.commit()
        for path, mtime_ns, source, _line, _name in selected:
            current = path.stat()
            if sqlite_file_times(current) is None:
                raise OSError(f"submission audit times outside SQLite range: {path}")
            if current.st_mtime_ns != mtime_ns or path.read_bytes() != source:
                raise OSError(f"submission audit source changed before deletion: {path}")
            path.unlink()
        sync_published_directory(home)
        sync_published_directory(directory)
        connection.execute("UPDATE progress SET cursor=?", (selected[-1][4],))
        return len(selected)
