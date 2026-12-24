"""Verify and retain full database recovery snapshots."""

from contextlib import closing, contextmanager
import errno
import os
import threading
from pathlib import Path
from sqlite3 import connect as _connect_snapshot_state

FULL_SNAPSHOT_VERIFY_SECONDS = 300.0
FULL_SNAPSHOT_VERIFY_MAX_SECONDS = 24 * 60 * 60.0
FULL_SNAPSHOT_VERIFY_GROWTH = 2.0
FULL_SNAPSHOT_MINIMUM_SECONDS = 0.001
FULL_SNAPSHOT_MINIMUM_GROWTH = 1.001
FULL_SNAPSHOT_PROGRESS_OPERATIONS = 1000
FULL_SNAPSHOT_RETRY_INITIAL_SECONDS = 60.0
FULL_SNAPSHOT_RETRY_MAX_SECONDS = 3600.0
FULL_SNAPSHOT_RETRY_GROWTH = 2.0
FULL_SNAPSHOT_REMOVALS_PER_TICK = 1
FULL_SNAPSHOT_BACKLOG_LIMIT = 10
FULL_SNAPSHOT_VERIFICATION_STATE = "full_snapshot_verification.sqlite3"
FULL_SNAPSHOT_VERIFICATION_LEASE = "full_snapshot_verification.lock"
FULL_SNAPSHOT_LEASE_MODE = 0o600
BACKGROUND_OWNER_LOCK_MODE = 0o644


class FullSnapshotIntegrityError(Exception):
    """The snapshot contents failed an integrity check."""


class BackgroundOwnerLockError(RuntimeError):
    """The owner lock mechanism could not be used."""


def acquire_background_owner_file_lock(path, *, mode=BACKGROUND_OWNER_LOCK_MODE):
    """Acquire a nonblocking owner lock, returning None only for contention."""
    try:
        import fcntl as _fcntl
        import os as _os
        fd = _os.open(str(path), _os.O_CREAT | _os.O_RDWR, mode)
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except OSError as error:
            _os.close(fd)
            if error.errno in (errno.EAGAIN, errno.EACCES):
                return None
            raise
    except (ImportError, OSError) as error:
        raise BackgroundOwnerLockError(f"owner lock {path}: {error}") from error
    return fd



def _full_snapshot_identity(path):
    """Track replacement and writes without treating a read's atime as a change."""
    status = path.stat()
    return [str(path.resolve()), status.st_dev, status.st_ino, status.st_mode, status.st_nlink,
            status.st_uid, status.st_gid, status.st_size, status.st_mtime_ns,
            status.st_ctime_ns]


def _open_full_snapshot_state_connection(path):
    """Open the compact state and append-only history under the verification lease."""
    connection = _connect_snapshot_state(path)
    connection.execute("CREATE TABLE IF NOT EXISTS snapshot_current (id INTEGER PRIMARY KEY, state TEXT NOT NULL)")
    connection.execute("CREATE TABLE IF NOT EXISTS snapshot_attempt_history "
                       "(sequence INTEGER PRIMARY KEY, identity TEXT NOT NULL, attempt TEXT NOT NULL)")
    connection.execute("CREATE INDEX IF NOT EXISTS snapshot_attempt_identity "
                       "ON snapshot_attempt_history(identity, sequence DESC)")
    return connection


def _read_full_snapshot_verification(path):
    import json

    with closing(_open_full_snapshot_state_connection(path)) as connection, connection:
        row = connection.execute("SELECT state FROM snapshot_current WHERE id = ?", (1,)).fetchone()
    return json.loads(row[0]) if row else {"attempts": [], "completed_bytes": 0, "completed_seconds": 0.0}


def _write_full_snapshot_verification(path, state):
    """Atomically publish current state, append each finished attempt and update totals."""
    import json

    with closing(_open_full_snapshot_state_connection(path)) as connection, connection:
        row = connection.execute("SELECT state FROM snapshot_current WHERE id = ?", (1,)).fetchone()
        previous = json.loads(row[0]) if row else {"attempts": []}
        old_attempts = previous.get("attempts", [])
        attempts = state.get("attempts", [])
        if old_attempts and attempts and old_attempts[-1]["outcome"] == "running" \
                and attempts[-1]["outcome"] != "running":
            attempt = attempts[-1]
            connection.execute("INSERT INTO snapshot_attempt_history (identity, attempt) VALUES (?, ?)",
                               (json.dumps(attempt["identity"]), json.dumps(attempt)))
            if attempt["outcome"] == "interrupted":
                state["interrupted_budget_seconds"] = max(
                    state.get("interrupted_budget_seconds", 0), attempt["budget_seconds"])
            if attempt["outcome"] == "ok" and attempt["elapsed_seconds"] > 0:
                state["completed_bytes"] += attempt["identity"][7]
                state["completed_seconds"] += attempt["elapsed_seconds"]
        state["attempts"] = attempts[-1:]
        connection.execute("INSERT OR REPLACE INTO snapshot_current (id, state) VALUES (?, ?)",
                           (1, json.dumps(state)))


def _last_full_snapshot_attempt(path, identity):
    """Look up one identity without reading the historical attempt log."""
    import json

    with closing(_open_full_snapshot_state_connection(path)) as connection, connection:
        row = connection.execute(
            "SELECT attempt FROM snapshot_attempt_history WHERE identity = ? ORDER BY sequence DESC LIMIT 1",
            (json.dumps(identity),),
        ).fetchone()
    return json.loads(row[0]) if row else None


def _full_snapshot_attempt_budget(attempts, identity, initial_budget, *, completed_bytes=None, completed_seconds=None,
                                  interrupted_budget=0):
    """Use observed throughput for new identities and grow interrupted budgets."""
    from spendguard.store.configuration import advisor_float

    maximum = max(FULL_SNAPSHOT_MINIMUM_SECONDS,
                  advisor_float("full_snapshot_verify_max_seconds", FULL_SNAPSHOT_VERIFY_MAX_SECONDS))
    initial = max(FULL_SNAPSHOT_MINIMUM_SECONDS,
                  advisor_float("full_snapshot_verify_initial_seconds", initial_budget))
    growth = max(FULL_SNAPSHOT_MINIMUM_GROWTH,
                 advisor_float("full_snapshot_verify_growth", FULL_SNAPSHOT_VERIFY_GROWTH))
    interrupted_budget = max([interrupted_budget] + [attempt["budget_seconds"] for attempt in attempts
                                                       if attempt["outcome"] == "interrupted"])
    if interrupted_budget:
        return min(maximum, interrupted_budget * growth)
    if completed_bytes is None:
        completed = [a for a in attempts if a["outcome"] == "ok" and a["elapsed_seconds"] > 0]
        completed_bytes = sum(a["identity"][7] for a in completed)
        completed_seconds = sum(a["elapsed_seconds"] for a in completed)
    if completed_bytes > 0:
        return min(maximum, max(FULL_SNAPSHOT_MINIMUM_SECONDS,
                                identity[7] * completed_seconds / completed_bytes * growth))
    return min(maximum, initial)


def _check_full_snapshot(path, deadline):
    """Run the entire SQLite check, interrupted only at its own deadline."""
    import sqlite3
    import time

    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                         timeout=max(0.0, deadline - time.monotonic())) as connection:
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline),
                                        FULL_SNAPSHOT_PROGRESS_OPERATIONS)
        schema = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='spend_events'"
        ).fetchone()
        if not schema or connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise FullSnapshotIntegrityError("newest full snapshot failed verification")


@contextmanager
def _full_snapshot_writer_exclusion(path):
    """Hold SQLite's writer lock, refusing any pre-existing live WAL."""
    import sqlite3

    wal = path.with_name(path.name + "-wal")
    if wal.exists():
        yield None
        return
    try:
        connection = _connect_snapshot_state(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0)
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        if "connection" in locals():
            connection.close()
        yield None
        return
    try:
        yield None if wal.exists() and wal.stat().st_size else connection
    finally:
        connection.close()

def _execute_full_snapshot_attempt(state_path, *, checker=None, monotonic=None):
    """Complete the already-recorded attempt while its caller holds the lease."""
    import sqlite3
    import time

    checker = checker or _check_full_snapshot
    monotonic = monotonic or time.monotonic
    state = _read_full_snapshot_verification(state_path)
    attempt = state["attempts"][-1]
    started = monotonic()
    try:
        path = Path(attempt["identity"][0])
        with _full_snapshot_writer_exclusion(path) as connection:
            if connection is None:
                attempt["outcome"] = "error"
                attempt["error"] = "snapshot writer exclusion unavailable"
            elif _full_snapshot_identity(path) != attempt["identity"]:
                attempt["outcome"] = "changed"
            else:
                checker(path, started + attempt["budget_seconds"])
                attempt["outcome"] = ("ok" if _full_snapshot_identity(path) == attempt["identity"]
                                      else "changed")
    except FullSnapshotIntegrityError as error:
        attempt["outcome"] = "integrity_failure"
        attempt["error"] = str(error)
    except sqlite3.DatabaseError as error:
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
            attempt["outcome"] = "interrupted"
        elif (getattr(error, "sqlite_errorcode", 0) or 0) & 0xff in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            attempt["outcome"] = "integrity_failure"
            attempt["error"] = str(error)
        else:
            attempt["outcome"] = "error"
            attempt["error"] = str(error)
    except Exception as error:
        attempt["outcome"] = "error"
        attempt["error"] = str(error)
    finally:
        attempt["elapsed_seconds"] = max(0.0, monotonic() - started)
        attempt["finished_at"] = time.time()
        _write_full_snapshot_verification(state_path, state)


FULL_SNAPSHOT_WAITER_THREAD_NAME = "spendguard-snapshot-verifier-wait"
_full_snapshot_waiters = []   # (waiter thread, verifier process) pairs
_full_snapshot_verifier_stopped = False
_full_snapshot_waiters_lock = threading.Lock()


def _reset_full_snapshot_waiters_in_child():
    global _full_snapshot_waiters, _full_snapshot_verifier_stopped, _full_snapshot_waiters_lock
    _full_snapshot_waiters = []
    _full_snapshot_verifier_stopped = False
    _full_snapshot_waiters_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_full_snapshot_waiters_in_child)


def stop_full_snapshot_verifier_waiters(deadline=None):
    """Leave verifier children running and bound waits on their reap threads."""
    global _full_snapshot_verifier_stopped
    with _full_snapshot_waiters_lock:
        _full_snapshot_verifier_stopped = True
        waiters = tuple(_full_snapshot_waiters)
    from spendguard.platform.package_process_lifecycle_hooks import join_package_exit_thread
    for thread, _process in waiters:
        join_package_exit_thread(thread, deadline)


def _start_full_snapshot_verifier(state_path, lease_fd):
    import subprocess
    import sys
    import threading

    if _full_snapshot_verifier_stopped:
        # After the interpreter-exit stop, no verifier restarts: verification is
        # deferrable by design, so a late call during shutdown simply skips it.
        return
    process = subprocess.Popen([sys.executable, "-m", "spendguard.platform.full_snapshot_retention",
                                str(state_path), str(lease_fd)], pass_fds=(lease_fd,),
                               start_new_session=True, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    waiter = threading.Thread(target=process.wait, name=FULL_SNAPSHOT_WAITER_THREAD_NAME, daemon=True)
    from spendguard.platform.package_process_lifecycle_hooks import EXIT_PHASE_LEDGER_WORKERS
    from spendguard.store.configuration import register_configured_package_exit_stop
    with _full_snapshot_waiters_lock:
        if _full_snapshot_verifier_stopped or not register_configured_package_exit_stop(
                "snapshot_verifier_waiters", EXIT_PHASE_LEDGER_WORKERS, stop_full_snapshot_verifier_waiters):
            return
        _full_snapshot_waiters[:] = [(t, p) for t, p in _full_snapshot_waiters if t.is_alive()]
        _full_snapshot_waiters.append((waiter, process))
        waiter.start()


def retain_verified_full_snapshots(directory=None, *, deadline_at=None, budget_seconds=FULL_SNAPSHOT_VERIFY_SECONDS,
                                   _start_verifier=None):
    """Schedule verification outside the caller and prune on a later invocation.

    ``budget_seconds`` bounds the caller's scan and pruning work and supplies the
    initial verifier budget; ``deadline_at`` may impose an earlier monotonic
    deadline. Verification is deferred, so a call can return without pruning.
    Pruning requires an unchanged verified successor under the verification lease.
    """
    import os
    import time

    from spendguard.store.configuration import advisor_float, home_dir

    directory = Path(directory) if directory is not None else home_dir() / "snapshots"
    if not directory.is_dir():
        return {"removed": 0}
    deadline = time.monotonic() + budget_seconds
    if deadline_at is not None:
        deadline = min(deadline, deadline_at)
    try:
        candidates = collect_full_snapshot_candidates(directory, deadline)
    except TimeoutError:
        return {"status": "deferred", "reason": "snapshot scan budget exhausted", "removed": 0}
    if len(candidates) < 2:
        return {"removed": 0}
    backlog = len(candidates) - 1
    if time.monotonic() >= deadline:
        return {"status": "deferred", "reason": "snapshot identity budget exhausted", "removed": 0, "prunable_backlog": backlog}
    newest = candidates[0]
    identity = _full_snapshot_identity(newest)
    state_dir = Path(home_dir())
    state_dir.mkdir(parents=True, exist_ok=True)
    state_path = state_dir / FULL_SNAPSHOT_VERIFICATION_STATE
    lease = acquire_background_owner_file_lock(state_dir / FULL_SNAPSHOT_VERIFICATION_LEASE, mode=FULL_SNAPSHOT_LEASE_MODE)
    if lease is None:
        return {"status": "deferred", "reason": "verification running", "removed": 0, "prunable_backlog": backlog}
    if lease < 0:
        raise RuntimeError("snapshot verification writer lock unavailable")
    try:
        state = _read_full_snapshot_verification(state_path)
        attempts = state.setdefault("attempts", [])
        if attempts and attempts[-1]["outcome"] == "running":
            attempts[-1]["outcome"] = "interrupted"
            attempts[-1]["elapsed_seconds"] = max(0.0, time.time() - attempts[-1]["started_at"])
            attempts[-1]["finished_at"] = time.time()
            _write_full_snapshot_verification(state_path, state)
        if attempts and attempts[-1]["outcome"] == "ok":
            verified_identity = attempts[-1]["identity"]
            for candidate in candidates[:-1]:
                if time.monotonic() >= deadline:
                    return {"status": "deferred", "reason": "snapshot identity budget exhausted", "removed": 0, "prunable_backlog": backlog}
                if str(candidate.resolve()) == verified_identity[0] and _full_snapshot_identity(candidate) == verified_identity:
                    newest, identity = candidate, verified_identity
                    break
        if time.monotonic() >= deadline:
            return {"status": "deferred", "reason": "snapshot identity budget exhausted", "removed": 0, "prunable_backlog": backlog}
        verified = _last_full_snapshot_attempt(state_path, identity)
        if verified and verified["outcome"] == "integrity_failure":
            raise RuntimeError("full snapshot verification failed: " + verified.get("error", "unknown error"))
        if not verified or verified["outcome"] != "ok":
            deferred = {"status": "deferred", "removed": 0, "prunable_backlog": backlog}
            if verified and verified["outcome"] == "error":
                deferred["verification_error"] = verified.get("error") or "unknown error"
            initial_retry = max(FULL_SNAPSHOT_MINIMUM_SECONDS, advisor_float(
                "full_snapshot_retry_initial_seconds", FULL_SNAPSHOT_RETRY_INITIAL_SECONDS))
            maximum_retry = max(initial_retry, advisor_float(
                "full_snapshot_retry_max_seconds", FULL_SNAPSHOT_RETRY_MAX_SECONDS))
            retry_growth = max(FULL_SNAPSHOT_MINIMUM_GROWTH, advisor_float(
                "full_snapshot_retry_growth", FULL_SNAPSHOT_RETRY_GROWTH))
            transient = verified and verified["outcome"] in ("error", "interrupted")
            prior_retry = verified.get("retry_seconds", initial_retry) if transient else initial_retry
            if transient and time.time() < verified.get("finished_at", 0) + prior_retry:
                return {**deferred, "reason": "verification retry backoff"}
            retry_seconds = min(maximum_retry, prior_retry * retry_growth) if transient else initial_retry
            previous = ([verified] if verified else []) + attempts[-1:]
            attempt_budget = _full_snapshot_attempt_budget(
                previous, identity, budget_seconds, completed_bytes=state["completed_bytes"],
                completed_seconds=state["completed_seconds"],
                interrupted_budget=state.get("interrupted_budget_seconds", 0))
            if time.monotonic() >= deadline:
                return {**deferred, "reason": "snapshot scheduling budget exhausted"}
            state["attempts"] = [{"identity": identity, "outcome": "running", "started_at": time.time(),
                                  "budget_seconds": attempt_budget, "retry_seconds": retry_seconds}]
            _write_full_snapshot_verification(state_path, state)
            try:
                if time.monotonic() >= deadline:
                    raise TimeoutError("snapshot scheduling budget exhausted")
                (_start_verifier or _start_full_snapshot_verifier)(state_path, lease)
            except Exception as error:
                state["attempts"][-1]["outcome"] = "interrupted"
                state["attempts"][-1]["elapsed_seconds"] = 0.0
                state["attempts"][-1]["finished_at"] = time.time()
                _write_full_snapshot_verification(state_path, state)
                reason = str(error) if isinstance(error, TimeoutError) else "verification start failed"
                return {**deferred, "reason": reason}
            return {**deferred, "reason": "verification scheduled"}
        if time.monotonic() >= deadline:
            return {"status": "deferred", "reason": "snapshot identity budget exhausted", "removed": 0, "prunable_backlog": backlog}
        with _full_snapshot_writer_exclusion(newest) as snapshot_lock:
            if snapshot_lock is None or _full_snapshot_identity(newest) != identity:
                return {"status": "deferred", "reason": "snapshot identity changed", "removed": 0, "prunable_backlog": backlog}
            return _prune_verified_full_snapshot_candidates(candidates, newest, identity, deadline)
    finally:
        os.close(lease)


def _prune_verified_full_snapshot_candidates(candidates, newest, identity, deadline):
    import time
    from spendguard.store.configuration import advisor_num

    removed = 0
    limit = advisor_num("full_snapshot_removals_per_tick", FULL_SNAPSHOT_REMOVALS_PER_TICK)
    if limit <= 0:
        return {"status": "deferred", "reason": "snapshot removal limit must be positive", "removed": 0,
                "prunable_backlog": len(candidates) - 1}
    verified_index = candidates.index(newest)
    for old in candidates[verified_index + 1:verified_index + limit + 1]:
        if time.monotonic() >= deadline:
            return {"status": "deferred", "reason": "snapshot prune budget exhausted", "removed": removed,
                    "prunable_backlog": len(candidates) - removed - 1}
        if _full_snapshot_identity(newest) != identity:
            return {"status": "deferred", "reason": "snapshot identity changed", "removed": removed,
                    "prunable_backlog": len(candidates) - removed - 1}
        if time.monotonic() >= deadline:
            return {"status": "deferred", "reason": "snapshot prune budget exhausted", "removed": removed,
                    "prunable_backlog": len(candidates) - removed - 1}
        old.unlink()
        for suffix in ("-wal", "-shm"):
            old.with_name(old.name + suffix).unlink(missing_ok=True)
        removed += 1
    if not removed and len(candidates) > 1:
        return {"status": "deferred", "reason": "snapshot pruning made no progress", "removed": 0,
                "prunable_backlog": len(candidates) - 1}
    return {"removed": removed, "remaining": len(candidates) - removed,
            "prunable_backlog": len(candidates) - removed - 1}

def collect_full_snapshot_candidates(directory, deadline):
    """Find eligible full snapshots within the shared verification deadline."""
    import time

    candidates = []
    for entry in directory.iterdir():
        if time.monotonic() >= deadline:
            raise TimeoutError("snapshot directory scan timed out")
        if entry.match("spend-*.db") and entry.is_file() and not entry.is_symlink():
            candidates.append(entry)
    keyed = []
    for path in candidates:
        if time.monotonic() >= deadline:
            raise TimeoutError("snapshot sort key collection timed out")
        keyed.append(((path.name.split("-", 2)[1], path.stat().st_mtime_ns), path))
    keyed.sort(key=lambda pair: pair[0], reverse=True)
    if time.monotonic() >= deadline:
        raise TimeoutError("snapshot sorting timed out")
    return [path for _, path in keyed]


SNAPSHOT_DEFERRAL_COUNT_LIMIT_DEFAULT = 3
SNAPSHOT_DEFERRAL_AGE_LIMIT_SECONDS_DEFAULT = 24 * 60 * 60
SNAPSHOT_MAINTENANCE_STATUS_FILENAME = "background_maintenance_status.json"
SNAPSHOT_LATEST_SUFFIX = ".snapshot-latest"


def read_snapshot_maintenance_status(path=None):
    """Read only the latest snapshot outcome, independent of retained history."""
    import json
    from spendguard.store.configuration import home_dir

    path = Path(path) if path is not None else Path(home_dir()) / SNAPSHOT_MAINTENANCE_STATUS_FILENAME
    latest = path.with_name(path.name + SNAPSHOT_LATEST_SUFFIX)
    try:
        with latest.open(encoding="utf-8") as stream:
            outcome = json.load(stream)
    except FileNotFoundError:
        outcome = None
    except (OSError, ValueError, UnicodeError) as error:
        outcome = {"name": "full_snapshot_retention", "error": {
            "class": "UnreadableSnapshotMaintenanceRecord", "message": str(error)}}
    return {"latest": {"full_snapshot_retention": outcome} if outcome else {}, "history": []}



def _sync_snapshot_maintenance_directory(directory):
    import os

    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _replace_snapshot_maintenance_json(path, value):
    import json
    import os
    import uuid

    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_snapshot_maintenance_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def publish_snapshot_maintenance_outcome(path, outcome):
    """Publish the last serialized snapshot outcome, with a diagnostic sequence."""
    path = Path(path)
    previous = read_snapshot_maintenance_status(path)["latest"].get("full_snapshot_retention") or {}
    verification_error = (outcome.get("result") or {}).get("verification_error")
    if verification_error and not outcome.get("error"):
        outcome = dict(outcome, error={"class": "FullSnapshotVerificationError", "message": verification_error})
    if previous.get("error") and not outcome.get("error") and (outcome.get("result") or {}).get("status") == "deferred":
        return previous
    sequence = previous.get("sequence", 0)
    if not isinstance(sequence, int) or sequence < 0:
        sequence = 0
    outcome = dict(outcome, sequence=sequence + 1)
    _replace_snapshot_maintenance_json(path.with_name(path.name + SNAPSHOT_LATEST_SUFFIX), outcome)
    return outcome


def snapshot_retention_deferral_health(now):
    """Summarize the current verification deferral streak for health displays."""
    import datetime
    from spendguard.store.configuration import advisor_float, advisor_num

    outcome = read_snapshot_maintenance_status()["latest"].get("full_snapshot_retention") or {}
    error = outcome.get("error")
    if error:
        return {"label": "full_snapshot_retention", "status": "RED",
                "detail": f"snapshot maintenance failed: {error.get('message', error)}"}
    result = outcome.get("result") or {}
    backlog = result.get("prunable_backlog", 0)
    backlog_limit = advisor_num("full_snapshot_backlog_limit", FULL_SNAPSHOT_BACKLOG_LIMIT)
    if result.get("prunable_backlog_growing") or backlog > backlog_limit:
        return {"label": "full_snapshot_retention", "status": "RED",
                "detail": f"snapshot pruning backlog {backlog} (limit {backlog_limit})"}
    if result.get("status") != "deferred":
        return None
    count = result.get("deferral_count", 1)
    started = result.get("deferral_started_at")
    age = max(0.0, now - datetime.datetime.fromisoformat(started).timestamp()) if started else 0.0
    count_limit = advisor_num("full_snapshot_deferral_count_limit", SNAPSHOT_DEFERRAL_COUNT_LIMIT_DEFAULT)
    age_limit = advisor_float("full_snapshot_deferral_age_limit_seconds", SNAPSHOT_DEFERRAL_AGE_LIMIT_SECONDS_DEFAULT)
    status = "RED" if count >= count_limit or age >= age_limit else "OBSERVED"
    return {"label": "full_snapshot_retention", "status": status,
            "detail": f"verification deferred {count} times over {age:.0f} seconds"}


if __name__ == "__main__":
    import sys

    _execute_full_snapshot_attempt(Path(sys.argv[1]))
