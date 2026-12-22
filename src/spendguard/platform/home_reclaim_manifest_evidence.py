"""Resumable evidence derived from a completed reclaim walk manifest."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
import time

from spendguard.platform.home_reclaim_path_safety import HomeReclaimRefusal, _assert_reclaim_path_safe
from spendguard.platform.home_reclaim_allocation_ownership import RECLAIM_NANOSECONDS_PER_SECOND
from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred
from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown, reclaim_cache_path_check
from spendguard.platform.platform_accessors import sqlite_file_identity_or_oserror

RECLAIM_EVIDENCE_BATCH_ROWS = 64


@dataclass(frozen=True)
class ReclaimManifestEvidence:
    size: int
    path_refusal: str | None
    symlink_refusal: str | None
    open_refusal: str | None
    max_mtime: float
    under_age: bool
    foreign_device: bool


def reclaim_manifest_evidence(manifest, home, protection, protect_nested, cutoff, open_snapshot, deadline):
    """Accumulate evidence in bounded, transactionally checkpointed pages."""
    if isinstance(open_snapshot, ReclaimReferenceUnknown):
        raise open_snapshot
    if not manifest.discovery_complete():
        raise RuntimeError("reclaim walk manifest is incomplete")
    root = manifest.root
    paths = sorted(str(item) for item in open_snapshot if isinstance(item, Path))
    identities = sorted((sqlite_file_identity_or_oserror(item[0]), sqlite_file_identity_or_oserror(item[1]))
                        for item in open_snapshot if isinstance(item, tuple))
    identity_set = set(identities)
    signature = json.dumps([str(home), str(root), protection, protect_nested, paths, identities], sort_keys=True)
    connection = manifest.connection
    with connection:
        connection.execute("CREATE TABLE IF NOT EXISTS reclaim_evidence_progress "
                           "(signature TEXT NOT NULL, cursor TEXT NOT NULL, state TEXT NOT NULL)")
    stored = connection.execute("SELECT signature, cursor, state FROM reclaim_evidence_progress").fetchone()
    if stored is not None and stored[0] != signature:
        with connection:
            connection.execute("DELETE FROM reclaim_evidence_progress")
        stored = None
    if stored:
        cursor, state = stored[1], json.loads(stored[2])
    else:
        path_refusal = next((f"open file within candidate: {path}" for path in paths
                             if Path(path) == root or Path(path).is_relative_to(root)), None)
        state = {"size": 0, "path_refusal": None, "symlink_refusal": None, "open_refusal": path_refusal,
                 "max_mtime_ns": None, "foreign_device": False}
        cursor = ""
    root_device = connection.execute("SELECT device FROM entries WHERE path = ?", (".",)).fetchone()[0]
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise ReclaimTickDeferred("reclaim evidence deferred: tick deadline")
        rows = manifest.reclaim_evidence_rows(cursor, RECLAIM_EVIDENCE_BATCH_ROWS)
        if not rows:
            break
        for relative, device, inode, mode, mtime_ns, size, *_ in rows:
            path = root if relative == "." else root / relative
            state["size"] += size
            previous = state["max_mtime_ns"]
            state["max_mtime_ns"] = mtime_ns if previous is None else max(previous, mtime_ns)
            state["foreign_device"] |= device != root_device
            if state["open_refusal"] is None and (sqlite_file_identity_or_oserror(device),
                                                   sqlite_file_identity_or_oserror(inode)) in identity_set:
                state["open_refusal"] = f"open file within candidate: {path}"
            if protect_nested:
                if stat.S_ISLNK(mode) and state["symlink_refusal"] is None:
                    try:
                        _assert_reclaim_path_safe(path, home, protection)
                    except (HomeReclaimRefusal, OSError) as error:
                        state["symlink_refusal"] = str(error)
                if state["path_refusal"] is None:
                    try:
                        reclaim_cache_path_check(path, protection, HomeReclaimRefusal)
                    except HomeReclaimRefusal as error:
                        state["path_refusal"] = str(error)
        cursor = rows[-1][0]
        with connection:
            connection.execute("DELETE FROM reclaim_evidence_progress")
            connection.execute("INSERT INTO reclaim_evidence_progress VALUES (?, ?, ?)",
                               (signature, cursor, json.dumps(state)))
    # Validation must finish in this tick: a cursor persisted across ticks would
    # itself become stale before it could authorize the completed evidence.
    validation_cursor = ""
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise ReclaimTickDeferred("reclaim directory validation deferred: tick deadline")
        rows = manifest.reclaim_evidence_rows(validation_cursor, RECLAIM_EVIDENCE_BATCH_ROWS)
        if not rows:
            break
        for relative, device, inode, mode, mtime_ns, *_ in rows:
            if not stat.S_ISDIR(mode):
                continue
            if deadline is not None and time.monotonic() >= deadline:
                raise ReclaimTickDeferred("reclaim directory validation deferred: tick deadline")
            try:
                descriptor = manifest._open_manifest_directory(relative)
                try:
                    current = os.fstat(descriptor)
                finally:
                    os.close(descriptor)
                unchanged = (sqlite_file_identity_or_oserror(current.st_dev), sqlite_file_identity_or_oserror(current.st_ino),
                             current.st_mtime_ns) == (device, inode, mtime_ns)
            except OSError:
                unchanged = False
            if not unchanged:
                manifest.discard()
                raise ReclaimTickDeferred("reclaim directory changed: discovery must restart")
        validation_cursor = rows[-1][0]
    max_mtime = state["max_mtime_ns"] / RECLAIM_NANOSECONDS_PER_SECOND
    return ReclaimManifestEvidence(state["size"], state["path_refusal"], state["symlink_refusal"],
                                   state["open_refusal"],
                                   max_mtime, max_mtime >= cutoff, state["foreign_device"])
