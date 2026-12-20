"""Verify and retain full database recovery snapshots."""

from pathlib import Path

FULL_SNAPSHOT_VERIFY_SECONDS = 300.0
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

    ``directory`` defaults to the configured home's snapshot directory.
    ``budget_seconds`` bounds the scan and SQLite check; ``deadline_at`` optionally
    imposes an earlier monotonic deadline. A completed pass returns ``removed``
    and, when candidates were checked, ``remaining``. Budget exhaustion returns
    ``status: deferred``, a reason and the number removed; callers should retry.
    No older copy is removed until a newer copy passes verification and its file
    identity remains unchanged. Corruption and unrelated SQLite errors raise.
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


SNAPSHOT_DEFERRAL_COUNT_LIMIT_DEFAULT = 3
SNAPSHOT_DEFERRAL_AGE_LIMIT_SECONDS_DEFAULT = 24 * 60 * 60
SNAPSHOT_MAINTENANCE_STATUS_FILENAME = "background_maintenance_status.json"


def read_snapshot_maintenance_status(path=None):
    """Read the compact maintenance status without opening the ledger."""
    import json
    from spendguard.store.configuration import home_dir

    path = Path(path) if path is not None else Path(home_dir()) / SNAPSHOT_MAINTENANCE_STATUS_FILENAME
    if not path.exists():
        return {"latest": {}, "history": []}
    return json.loads(path.read_text(encoding="utf-8"))


def snapshot_retention_deferral_health(now):
    """Summarize the current verification deferral streak for health displays."""
    import datetime
    from spendguard.store.configuration import advisor_num

    result = (read_snapshot_maintenance_status()["latest"].get("full_snapshot_retention") or {}).get("result") or {}
    if result.get("status") != "deferred":
        return None
    count = result.get("deferral_count", 1)
    started = result.get("deferral_started_at")
    age = max(0.0, now - datetime.datetime.fromisoformat(started).timestamp()) if started else 0.0
    count_limit = advisor_num("full_snapshot_deferral_count_limit", SNAPSHOT_DEFERRAL_COUNT_LIMIT_DEFAULT)
    age_limit = advisor_num("full_snapshot_deferral_age_limit_seconds", SNAPSHOT_DEFERRAL_AGE_LIMIT_SECONDS_DEFAULT)
    status = "RED" if count >= count_limit or age >= age_limit else "OBSERVED"
    return {"label": "full_snapshot_retention", "status": status,
            "detail": f"verification deferred {count} times over {age:.0f} seconds"}
