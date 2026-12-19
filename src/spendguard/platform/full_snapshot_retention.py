"""Verify and retain full database recovery snapshots."""

from pathlib import Path

FULL_SNAPSHOT_VERIFY_SECONDS = 60.0
FULL_SNAPSHOT_PROGRESS_OPERATIONS = 1000
FULL_SNAPSHOT_REMOVALS_PER_TICK = 1


def _full_snapshot_identity(path):
    """Track replacement and writes without treating a read's atime as a change."""
    status = path.stat()
    return (status.st_dev, status.st_ino, status.st_mode, status.st_nlink,
            status.st_uid, status.st_gid, status.st_size, status.st_mtime_ns,
            status.st_ctime_ns)


def retain_verified_full_snapshots(directory=None, *, deadline_at=None, budget_seconds=FULL_SNAPSHOT_VERIFY_SECONDS):
    """Prune one older copy only after a newer SQLite backup passes quick_check.

    The directory walk and verification share a deadline. Budget exhaustion defers
    without pruning; corrupt backups and unrelated SQLite errors still raise.
    """
    import sqlite3
    import time

    from spendguard.store.configuration import home_dir

    directory = Path(directory) if directory is not None else home_dir() / "snapshots"
    if not directory.is_dir():
        return {"removed": 0}
    deadline = time.monotonic() + budget_seconds
    if deadline_at is not None:
        deadline = min(deadline, deadline_at)
    try:
        candidates = collect_full_snapshot_candidates(directory, deadline)
    except TimeoutError:
        return {"status": "deferred", "reason": "verification budget exhausted", "removed": 0}
    if len(candidates) < 2:
        return {"removed": 0}
    newest = candidates[0]
    before = _full_snapshot_identity(newest)
    try:
        with sqlite3.connect(newest.resolve().as_uri() + "?mode=ro", uri=True,
                             timeout=max(0.0, deadline - time.monotonic())) as connection:
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline),
                                            FULL_SNAPSHOT_PROGRESS_OPERATIONS)
            schema = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='spend_events'"
            ).fetchone()
            if not schema or connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise sqlite3.DatabaseError("newest full snapshot failed verification")
    except sqlite3.OperationalError as error:
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT and time.monotonic() >= deadline:
            return {"status": "deferred", "reason": "verification budget exhausted", "removed": 0}
        raise
    if _full_snapshot_identity(newest) != before:
        raise RuntimeError("newest full snapshot changed during verification")
    removed = 0
    for old in candidates[1:FULL_SNAPSHOT_REMOVALS_PER_TICK + 1]:
        if time.monotonic() >= deadline:
            return {"status": "deferred", "reason": "verification budget exhausted", "removed": removed}
        if _full_snapshot_identity(newest) != before:
            raise RuntimeError("snapshot changed after verification")
        old.unlink()
        for suffix in ("-wal", "-shm"):
            old.with_name(old.name + suffix).unlink(missing_ok=True)
        removed += 1
    return {"removed": removed, "remaining": len(candidates) - removed}


def collect_full_snapshot_candidates(directory, deadline):
    """Find eligible full snapshots within the shared verification deadline."""
    import time

    candidates = []
    for entry in directory.iterdir():
        if time.monotonic() >= deadline:
            raise TimeoutError("snapshot directory scan timed out")
        if entry.match("spend-*.db") and entry.is_file() and not entry.is_symlink():
            candidates.append(entry)
    candidates.sort(key=lambda path: (path.name.split("-", 2)[1], path.stat().st_mtime_ns), reverse=True)
    return candidates
