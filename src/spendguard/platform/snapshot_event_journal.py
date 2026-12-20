"""Fold and compact snapshot events without blocking their appenders.

The background owner rotates the active journal to a pending inode. Writers
retry an append if that inode is no longer active. Compaction is therefore
safe for completed writes, including writers paused across rotation.
"""

# Queue archive helpers require serialized writers; this journal supports concurrent single-write appends.

import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

from spendguard.platform import snapshot_compact_store as compact_store

SNAPSHOT_EVENT_SUFFIX = ".snapshot-event"
SNAPSHOT_PENDING_SUFFIX = ".pending"
SNAPSHOT_ARCHIVE_SUFFIX = ".archive"
SNAPSHOT_CHECKPOINT_KEY = "snapshot_event_checkpoint"
SNAPSHOT_MARKER_SUFFIX = ".markers"
SNAPSHOT_COMMIT_SUFFIX = ".commit"
SNAPSHOT_HISTORY_LIMIT = 100


def _snapshot_event_identity(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return [stat.st_dev, stat.st_ino]


def _snapshot_event_unreadable(detail):
    return {"name": "full_snapshot_retention", "result": None,
            "error": {"class": "UnreadableSnapshotMaintenanceRecord", "message": detail}}


def _decode_snapshot_event_line(line, directory):
    try:
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError("event is not an object")
        if "event_id" in event and not isinstance(event["event_id"], str):
            raise ValueError("invalid event identity")
        if "detail_file" in event:
            name = event["detail_file"]
            if not isinstance(name, str) or Path(name).name != name:
                raise ValueError("invalid detail filename")
            event_id = event.get("event_id")
            event = json.loads((directory / name).read_text(encoding="utf-8"))
            if not isinstance(event, dict) or event.get("event_id") != event_id:
                raise ValueError("detail record identity mismatch")
        return event
    except (ValueError, OSError, UnicodeError) as error:
        return _snapshot_event_unreadable(str(error))


def _snapshot_event_marker_directory(status_path):
    active = status_path.with_name(status_path.name + SNAPSHOT_EVENT_SUFFIX)
    return compact_store.snapshot_compact_store_path(active)


def _snapshot_event_is_committed(status, store, event_id):
    checkpoint = status.get(SNAPSHOT_CHECKPOINT_KEY, {})
    return compact_store.is_snapshot_event_committed(store, event_id, checkpoint.get("transaction"))


def _fold_snapshot_event_bytes(status, content, directory, marker_directory=None, new_ids=None):
    history = status.setdefault("history", [])
    latest = status.setdefault("latest", {})
    seen = {entry.get("event_id") for entry in history if entry.get("event_id")}
    for line in content.splitlines(keepends=True):
        if not line.strip():
            continue
        event = _decode_snapshot_event_line(line, directory)
        if not line.endswith(b"\n") and (event.get("event_id") or (event.get("error") or {}).get("class")
                                          == "UnreadableSnapshotMaintenanceRecord"):
            event = _snapshot_event_unreadable("incomplete final snapshot maintenance record")
        event_id = event.get("event_id")
        if event_id and (event_id in seen or (marker_directory is not None and
                _snapshot_event_is_committed(status, marker_directory, event_id))):
            continue
        previous = latest.get("full_snapshot_retention") or {}
        result = event.get("result") or {}
        if not (previous.get("error") and not event.get("error") and isinstance(result, dict)
                and result.get("status") == "deferred"):
            latest["full_snapshot_retention"] = event
        if event_id:
            seen.add(event_id)
            if new_ids is not None:
                new_ids.add(event_id)
        history.append(event)
    return status


def _fold_snapshot_event_continuation(status, content, directory, marker_directory=None, new_ids=None):
    """Skip a previously reported malformed record through its next delimiter."""
    boundary = content.find(b"\n")
    if boundary < 0:
        return True
    _fold_snapshot_event_bytes(status, content[boundary + 1:], directory, marker_directory, new_ids)
    return False


def read_snapshot_event_status(status_path):
    """Fold a stable view of the checkpointed status and unarchived events."""
    path = Path(status_path)
    active = path.with_name(path.name + SNAPSHOT_EVENT_SUFFIX)
    pending = active.with_name(active.name + SNAPSHOT_PENDING_SUFFIX)
    while True:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raw = b'{"latest":{},"history":[]}'
        status = json.loads(raw)
        before = (_snapshot_event_identity(pending), _snapshot_event_identity(active))
        checkpoint = status.get(SNAPSHOT_CHECKPOINT_KEY, {})
        for event_path, identity in ((pending, before[0]), (active, before[1])):
            if identity is None:
                continue
            try:
                with event_path.open("rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if [opened.st_dev, opened.st_ino] != identity:
                        break
                    if event_path == pending and checkpoint.get("identity") == identity:
                        stream.seek(checkpoint.get("offset", 0))
                    content = stream.read()
                    if event_path == pending and checkpoint.get("identity") == identity and checkpoint.get("partial"):
                        _fold_snapshot_event_continuation(status, content, path.parent, _snapshot_event_marker_directory(path))
                    else:
                        if event_path == pending and checkpoint.get("identity") == identity:
                            content = base64.b64decode(checkpoint.get("fragment", "")) + content
                        _fold_snapshot_event_bytes(status, content, path.parent, _snapshot_event_marker_directory(path))
            except FileNotFoundError:
                break
            except OSError as error:
                event = _snapshot_event_unreadable(f"snapshot event index unavailable: {error}")
                status.setdefault("history", []).append(event)
                status.setdefault("latest", {})["full_snapshot_retention"] = event
        else:
            try:
                current = path.read_bytes()
            except FileNotFoundError:
                current = b'{"latest":{},"history":[]}'
            if raw == current and before == (_snapshot_event_identity(pending), _snapshot_event_identity(active)):
                return status


def _sync_snapshot_event_directory(directory):
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_snapshot_event_bytes(path, content):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex)
    try:
        with temporary.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_snapshot_event_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def compact_snapshot_maintenance_events(status_path, *, byte_budget, deadline):
    """Archive a bounded pending prefix, then checkpoint its folded state.

    Caller is the single background owner. Archive segments and detail files
    are retained; checkpointing never precedes durable archive publication.
    """
    path = Path(status_path)
    active = path.with_name(path.name + SNAPSHOT_EVENT_SUFFIX)
    pending = active.with_name(active.name + SNAPSHOT_PENDING_SUFFIX)
    if not active.exists() and not pending.exists():
        return {"status": "complete", "bytes": 0}
    import fcntl

    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if time.monotonic() >= deadline:
            return {"status": "deferred", "reason": "deadline"}
        if not pending.exists():
            try:
                os.replace(active, pending)
            except FileNotFoundError:
                return {"status": "complete", "bytes": 0}
            _sync_snapshot_event_directory(path.parent)
        try:
            status = json.loads(path.read_bytes())
        except FileNotFoundError:
            status = {"latest": {}, "history": []}
        identity = _snapshot_event_identity(pending)
        checkpoint = status.get(SNAPSHOT_CHECKPOINT_KEY, {})
        markers = _snapshot_event_marker_directory(path)
        previous_transaction = checkpoint.get("transaction")
        if previous_transaction:
            compact_store.commit_snapshot_event_transaction(markers, previous_transaction)
        offset = checkpoint.get("offset", 0) if checkpoint.get("identity") == identity else 0
        partial = checkpoint.get("partial", False) if checkpoint.get("identity") == identity else False
        fragment = base64.b64decode(checkpoint.get("fragment", "")) if checkpoint.get("identity") == identity else b""
        with pending.open("rb") as stream:
            stream.seek(offset)
            chunk = stream.read(byte_budget)
            at_end = stream.read(1) == b""
        if not at_end:
            boundary = chunk.rfind(b"\n")
            if boundary >= 0:
                chunk = chunk[:boundary + 1]
        if chunk:
            digest = hashlib.sha256(chunk).hexdigest()
            segment_name = "-".join(map(str, identity + [offset, len(chunk)])) + "-" + digest
            transaction = hashlib.sha256(segment_name.encode("utf-8")).hexdigest()
            compact_store.store_snapshot_event_segment(markers, transaction, gzip.compress(chunk, mtime=0))
            _sync_snapshot_event_directory(path.parent)
            base = hashlib.sha256(json.dumps(status, sort_keys=True).encode()).hexdigest()
            position, saved = compact_store.load_snapshot_event_fold(markers, transaction, base)
            content = fragment + chunk
            if saved:
                state = json.loads(saved)
                status, partial, fragment = state["status"], state["partial"], base64.b64decode(state["fragment"])
            else:
                status.setdefault(SNAPSHOT_CHECKPOINT_KEY, {})["transaction"] = transaction
                fragment = b""
            while position < len(content):
                boundary = content.find(b"\n", position)
                end = boundary + 1 if boundary >= 0 else len(content)
                line = content[position:end]
                new_ids = set()
                if partial:
                    partial = boundary < 0
                elif boundary < 0 and not at_end:
                    fragment = line
                    if len(fragment) > os.pathconf(path.parent, "PC_PIPE_BUF"):
                        event = _snapshot_event_unreadable("snapshot maintenance record exceeds atomic append size")
                        status.setdefault("history", []).append(event)
                        status.setdefault("latest", {})["full_snapshot_retention"] = event
                        fragment = b""
                        partial = True
                else:
                    _fold_snapshot_event_bytes(status, line, path.parent, markers, new_ids)
                position = end
                status["history"] = status.get("history", [])[-SNAPSHOT_HISTORY_LIMIT:]
                state = {"status": status, "partial": partial, "fragment": base64.b64encode(fragment).decode("ascii")}
                compact_store.save_snapshot_event_fold(markers, transaction, base, position, json.dumps(state), new_ids)
                if time.monotonic() >= deadline:
                    return {"status": "deferred", "reason": "deadline", "bytes": 0}
            status["history"] = status["history"][-SNAPSHOT_HISTORY_LIMIT:]
            status[SNAPSHOT_CHECKPOINT_KEY] = {"identity": identity, "offset": offset + len(chunk), "partial": partial, "fragment": base64.b64encode(fragment).decode("ascii"), "transaction": transaction}
            _atomic_snapshot_event_bytes(path, json.dumps(status, separators=(",", ":")).encode())
        if at_end:
            pending.unlink()
            _sync_snapshot_event_directory(path.parent)
        return {"status": "complete" if at_end else "deferred", "bytes": len(chunk)}
