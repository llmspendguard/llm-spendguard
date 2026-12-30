"""Bounded single-owner ledger write queue with cross-process transaction admission.

Callbacks preserve read/modify/write transactions and return values; SQL-only queues
cannot safely express the ledger's hash-chained audit operations.

Global lock order: acquire and release subsystem locks INSIDE writer callbacks,
never around synchronous writer dispatch (including read-lease schema initialization).
Independent SQLite read leases need no subsystem lock; SQLite supplies their snapshots.
"""
import contextvars
import contextlib
import os
import math
import queue
import threading
import pathlib
import fcntl
import time
import itertools
import sqlite3
from functools import partial
from concurrent.futures import Future, InvalidStateError, TimeoutError as FutureTimeoutError

from ... import config
from . import ledger_write_decorators
from . import ledger_writer_accessors
from .ledger_write_decorators import best_effort_ledger_function, serialize_ledger_function  # noqa: F401  (public re-export: callers importing the decorators from ledger_writer keep resolving after the move to the leaf)

LEDGER_WRITER_QUEUE_CAPACITY = 256
LEDGER_WRITER_IDLE_SECONDS = 60.0
LEDGER_WRITER_THREAD_NAME = "spendguard-ledger-writer"
LEDGER_WRITER_LOCK_SUFFIX = ".writer.lock"
LEDGER_WRITER_LOCK_HOLDER_SUFFIX = ".writer.lock.holder"
LEDGER_WRITER_DEADLINE_POLL_DIVISOR = 64
LEDGER_WRITER_BACKGROUND_POLL_SECONDS = 0.05
SQLITE_PRIMARY_ERROR_MASK = 0xff


LEDGER_DEADLETTER_LOCK_SUFFIX = ".lock"
LEDGER_DEADLETTER_DIRECTORY_MODE = 0o700
LEDGER_DEADLETTER_SIDE_SUFFIX = config.LEDGER_DEADLETTER_SIDE_SUFFIX
LEDGER_DEADLETTER_SIDE_COORD_SUFFIX = ".admission.lock"
LEDGER_DEADLETTER_SIDE_SEQUENCE_WIDTH = 20
LEDGER_DEADLETTER_LIVE_POLL_S = 0.005

# Admission serializes the choice between the main spool and sidecars. Once a
# sidecar exists, later live rows follow it so a conversation's intents keep
# their order even while replay holds the main spool lock. The coordinator is
# held only during this choice and the durable publish, never for replay.


def locked_spend_deadletter_path(path):
    from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope
    return config.locked_file_path_until_request_deadline(
        path, lock_suffix=LEDGER_DEADLETTER_LOCK_SUFFIX,
        directory_mode=LEDGER_DEADLETTER_DIRECTORY_MODE,
        request_scope=resolve_current_ledger_request_scope,
        require_live=require_ledger_writer_request_live,
        poll_divisor=LEDGER_WRITER_DEADLINE_POLL_DIVISOR)


spend_deadletter_side_paths = partial(config.ordered_atomic_sidecar_paths, side_suffix=LEDGER_DEADLETTER_SIDE_SUFFIX)


def locked_live_spend_deadletter_admission(path):
    """Reserve the next live append; give up the main lock after a bounded wait."""
    wait_s = float(config._cfg_get(
        "ledger", "deadletter_live_lock_wait_s", config.LEDGER_DEADLETTER_LIVE_LOCK_WAIT_S))
    if not 0 < wait_s < float("inf"):
        raise ValueError("ledger.deadletter_live_lock_wait_s must be positive and finite")
    return config.bounded_file_admission(
        path, coordinator_suffix=LEDGER_DEADLETTER_SIDE_COORD_SUFFIX,
        main_lock_suffix=LEDGER_DEADLETTER_LOCK_SUFFIX, wait_s=wait_s,
        poll_s=LEDGER_DEADLETTER_LIVE_POLL_S, sidecar_paths=spend_deadletter_side_paths,
        directory_mode=LEDGER_DEADLETTER_DIRECTORY_MODE)


def append_spend_deadletter_event(path, payload, *, apply_if_unqueued=None, allow_side=True):
    """Return only after the complete retry evidence is durably written."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_evidence_persistence_scope as ledger_evidence_persistence_scope
    admission = locked_live_spend_deadletter_admission if allow_side else locked_spend_deadletter_path
    with ledger_evidence_persistence_scope(), admission(path) as retry_path:
        if retry_path is None:
            return config.publish_atomic_json_sidecar(
                path, payload, side_suffix=LEDGER_DEADLETTER_SIDE_SUFFIX,
                sequence_width=LEDGER_DEADLETTER_SIDE_SEQUENCE_WIDTH,
                sidecar_paths=spend_deadletter_side_paths)
        if allow_side and apply_if_unqueued is not None and apply_if_unqueued(retry_path):
            return retry_path
        append_locked_spend_deadletter_event(retry_path, payload)
        return retry_path


append_locked_spend_deadletter_event = config.append_complete_jsonl_record



def _ledger_writer_lock_holder_path(lock_path):
    """The diagnostic sidecar naming the process that currently holds the writer lease.

    Kept separate from the flock'd lock file so stamping the holder never changes the
    lock fd's write semantics. Best-effort only: a reader never blocks the lease on it.
    """
    return pathlib.Path(str(lock_path) + LEDGER_WRITER_LOCK_HOLDER_SUFFIX)


def stamp_ledger_writer_lock_holder(lock_path):
    """Record this process as the writer-lease holder, for a blocked waiter to read.

    Diagnostic only: any failure is swallowed so lock bookkeeping never breaks a write.
    """
    try:
        _ledger_writer_lock_holder_path(lock_path).write_text(
            f"pid {os.getpid()} ({LEDGER_WRITER_THREAD_NAME})")
    except OSError:
        pass


def read_ledger_writer_lock_holder(lock_path):
    """Read the current writer-lease holder stamp, or None when it cannot be read.

    Diagnostic only: a missing, empty, or unreadable stamp yields None rather than raise.
    """
    try:
        holder = _ledger_writer_lock_holder_path(lock_path).read_text().strip()
    except OSError:
        return None
    return holder or None


def annotate_ledger_writer_lock_holder(contended_error, lock_path):
    """Name the current writer-lease holder on a contention deadline, at most once.

    The caller's wait on the writer thread and the thread's own lease poll are a RACE:
    either can raise the ``LedgerQueryDeadline`` the caller receives, and only one of
    them held the holder note before. Routing BOTH raise sites through this helper means
    a contended write names who holds the lock regardless of which site wins the race.
    Best-effort/diagnostic: no-ops when the holder is unknown or already named, so a
    missing stamp or a second pass never changes control flow.
    """
    holder = read_ledger_writer_lock_holder(lock_path)
    if holder is None:
        return
    holder_note = f"ledger writer lock {lock_path} still held by {holder}"
    if holder_note in getattr(contended_error, "__notes__", ()):
        return
    contended_error.add_note(holder_note)


_ledger_writer_registry = {}
_ledger_writer_registry_lock = threading.RLock()
_ledger_writer_local = threading.local()
_ledger_writer_registry_pid = os.getpid()
_ledger_writer_startup_test_hook = None
_ledger_bulk_scope_path = contextvars.ContextVar("ledger_bulk_scope_path", default=None)
_ledger_nested_savepoint_sequence = itertools.count()
LEDGER_NESTED_SAVEPOINT_PREFIX = "ledger_nested_write_"


def execute_ledger_savepoint_cleanup(connection, statement):
    """Transaction cleanup must remain possible after request abandonment."""
    native_connection = getattr(connection, "_native_reconcile_connection", connection)
    sqlite3.Connection.execute(native_connection, statement).close()


@contextlib.contextmanager
def isolate_nested_ledger_write(connection, *, sql_connection=None, acquire_sqlite_writer=True,
                                sqlite_busy_timeout_ms=None):
    """Make a caught inline failure atomic without owning the outer transaction.

    BEGIN keeps RELEASE from committing when this is the outer scope's first
    write. Commit deferral also covers legacy callbacks that call commit().
    A deliberate owner abort already removed every savepoint; never roll twice.
    """
    require_ledger_writer_request_live()
    statement_connection = connection if sql_connection is None else sql_connection
    if not connection.in_transaction and not acquire_sqlite_writer:
        statement_connection.execute("BEGIN")
    elif not connection.in_transaction:
        from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_admission_deadline
        deadline_at = resolve_ledger_admission_deadline()
        native_connection = getattr(connection, "_native_reconcile_connection", connection)
        previous_timeout = sqlite3.Connection.execute(native_connection, "PRAGMA busy_timeout").fetchone()[0]
        contention_timeout_precedes_deadline = False
        if deadline_at is not None:
            remaining_ms = max(0, int((deadline_at - time.monotonic()) * config.LEDGER_TIMEOUT_MS_PER_S))
            if sqlite_busy_timeout_ms is not None:
                contention_timeout_precedes_deadline = sqlite_busy_timeout_ms < remaining_ms
                remaining_ms = min(remaining_ms, sqlite_busy_timeout_ms)
            sqlite3.Connection.execute(native_connection, f"PRAGMA busy_timeout={remaining_ms}")
        try:
            statement_connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            require_ledger_writer_request_live()
            if deadline_at is not None and not contention_timeout_precedes_deadline and error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline
                from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope
                scope = resolve_current_ledger_request_scope()
                raise LedgerQueryDeadline(scope.deadline_s) from error
            raise
        finally:
            if deadline_at is not None:
                sqlite3.Connection.execute(native_connection, f"PRAGMA busy_timeout={previous_timeout}")
    savepoint_name = LEDGER_NESTED_SAVEPOINT_PREFIX + str(next(_ledger_nested_savepoint_sequence))
    previous_defer = ledger_connection_commit_deferred(connection)
    # Plain SQLite connections cannot hold the commit-deferral marker; their
    # savepoint still protects the nested write and is cleaned up below.
    # Wrapped ledger connections retain the marker across nested scopes.
    tracks_commit_deferral = hasattr(connection, "__dict__")
    if tracks_commit_deferral:
        connection._ledger_bulk_commit_deferred = True
    try:
        statement_connection.execute(f"SAVEPOINT {savepoint_name}")
        try:
            yield
            require_ledger_writer_request_live()
            if connection.in_transaction and not getattr(connection, "_ledger_writer_transaction_aborted", False):
                execute_ledger_savepoint_cleanup(connection, f"RELEASE SAVEPOINT {savepoint_name}")
        except BaseException:
            if connection.in_transaction and not getattr(connection, "_ledger_writer_transaction_aborted", False):
                try:
                    execute_ledger_savepoint_cleanup(connection, f"ROLLBACK TO SAVEPOINT {savepoint_name}")
                    execute_ledger_savepoint_cleanup(connection, f"RELEASE SAVEPOINT {savepoint_name}")
                except BaseException:
                    # Expired cursor scopes can refuse cleanup SQL. Fail closed
                    # at the authoritative owner rather than retain any rows.
                    if current_ledger_writer_connection() is connection:
                        abort_current_ledger_writer_transaction()
                    elif connection.in_transaction:
                        connection.rollback()
                    # Keep the original attempted-write error: retry accounting
                    # must not mistake cleanup expiry for an untouched entry.
                getattr(connection, "_ledger_writer_schema_keys", set()).clear()
            raise
    finally:
        if tracks_commit_deferral:
            connection._ledger_bulk_commit_deferred = previous_defer


def ledger_bulk_scope_matches(path):
    """Whether this caller belongs to the reserved transaction for this file."""
    binding = _ledger_bulk_scope_path.get()
    return binding is not None and binding[0] == os.path.realpath(os.fspath(path))


def reserved_ledger_bulk_read_connection(path):
    """Return the transaction handle bound to this caller's bulk scope."""
    return _ledger_bulk_scope_path.get()[1] if ledger_bulk_scope_matches(path) else None


@contextlib.contextmanager
def bind_reserved_ledger_bulk_reads(path, connection):
    """Bind reports to the same handle as both writer-owned and maintenance bulk."""
    token = _ledger_bulk_scope_path.set((os.path.realpath(os.fspath(path)), connection))
    try:
        yield
    finally:
        _ledger_bulk_scope_path.reset(token)


def ledger_connection_commit_deferred(connection):
    """The reserved connection, rather than any facade, owns deferred commits."""
    return getattr(connection, "_ledger_bulk_commit_deferred", False)


def require_ledger_writer_request_live():
    """Reject abandonment and expired ledger work before SQL and commit."""
    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline
    from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope as current_ledger_request_scope
    scope = current_ledger_request_scope()
    if scope is not None:
        scope.require_ledger_request_live()
        if scope.ledger_operation_budget and time.monotonic() >= scope.deadline_at:
            raise LedgerQueryDeadline(scope.deadline_s)


@contextlib.contextmanager
def deadline_ledger_writer_lock(lock, *, deadline_at=None):
    """Apply the request's absolute budget to every writer-side Python lock.

    With no request scope (the fire-and-forget spend path) the admission funnel
    returns no deadline, so the acquire falls back to the ledger durability budget.
    This keeps a writer lock held across a dispatch from wedging the caller
    indefinitely, without disturbing the connection reclamation path that reads a
    ``None`` admission deadline as its own signal.
    """
    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline
    from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope as current_ledger_request_scope, resolve_effective_ledger_admission_deadline as effective_ledger_admission_deadline
    scope = current_ledger_request_scope()
    require_ledger_writer_request_live()
    deadline_at = effective_ledger_admission_deadline(deadline_at)
    if deadline_at is None:
        deadline_at = time.monotonic() + config.LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S
    acquired = lock.acquire(timeout=max(0, deadline_at - time.monotonic()))
    if not acquired:
        raise LedgerQueryDeadline(scope.deadline_s if scope is not None
                                  else config.LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S)
    try:
        require_ledger_writer_request_live()
        yield
    finally:
        lock.release()


def reset_inherited_ledger_writer_owners():
    """Discard child-only state without unlocking a live parent's flock lease."""
    global _ledger_writer_registry_pid, _ledger_writer_registry_lock
    for inherited_owner in _ledger_writer_registry.values():
        if inherited_owner.write_lock_handle is not None:
            inherited_owner.write_lock_handle.close()
            inherited_owner.write_lock_handle = None
    _ledger_writer_registry.clear()
    _ledger_writer_local.owner = None
    _ledger_writer_registry_lock = threading.RLock()
    _ledger_writer_registry_pid = os.getpid()


os.register_at_fork(after_in_child=reset_inherited_ledger_writer_owners)


def current_ledger_writer_connection(path=None):
    """Borrow the owner handle only from its executing worker thread."""
    owner = getattr(_ledger_writer_local, "owner", None)
    if owner is None:
        return None
    if path is not None and os.path.realpath(os.fspath(path)) != owner.path:
        return None
    return owner.connection


def abort_current_ledger_writer_transaction(*, reset=False, path=None):
    """Abort the active owner once; keep its handle alive until callback unwinds."""
    connection = current_ledger_writer_connection(path)
    if connection is None:
        return False
    connection._ledger_writer_transaction_aborted = True
    if reset:
        connection._ledger_writer_reset_pending = True
    if connection.in_transaction:
        connection.rollback()
    connection._ledger_writer_schema_keys.clear()
    return True


class _LedgerWriteOwner:
    def __init__(self, path, *, startup_parent_scope=None):
        self.path = path
        self.connection = None
        self.admission = threading.RLock()
        self.defer_commit = False
        self.write_lock_depth = 0
        self.write_lock_handle = None
        capacity = int(config._cfg_get("ledger", "writer_queue_capacity", LEDGER_WRITER_QUEUE_CAPACITY))
        self.idle_seconds = float(config._cfg_get("ledger", "writer_idle_seconds", LEDGER_WRITER_IDLE_SECONDS))
        if capacity <= 0 or not math.isfinite(self.idle_seconds) or self.idle_seconds <= 0:
            raise ValueError("invalid ledger writer queue capacity or idle interval")
        self.failure = None
        self.retired = False
        self.stopping = False
        self.last_activity = time.monotonic()
        self.ready = threading.Event()
        self.jobs = queue.Queue(maxsize=capacity)
        self.background_jobs = queue.Queue(maxsize=capacity)
        self.background_pending = set()
        self.background_pending_lock = threading.Lock()
        startup_context = contextvars.Context()
        self.thread = threading.Thread(target=lambda: startup_context.run(
            self._serve_with_ledger_startup_scope, startup_parent_scope),
                                       name=LEDGER_WRITER_THREAD_NAME, daemon=True)

    def _serve_with_ledger_startup_scope(self, parent_scope):
        from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_evidence_persistence_scope as ledger_evidence_persistence_scope
        from spendguard.store.spend_search.ledger_read_contracts import LEDGER_SCHEMA_STARTUP_SCOPE
        marker = LEDGER_SCHEMA_STARTUP_SCOPE.set(True)
        try:
            startup_budget = config.LEDGER_STARTUP_BUDGET_S
            if parent_scope is not None:
                startup_budget = min(startup_budget, parent_scope.deadline_s)
            with ledger_evidence_persistence_scope(
                    parent_scope=parent_scope, deadline_s=startup_budget) as startup_scope:
                if parent_scope is not None and parent_scope.ledger_operation_budget:
                    startup_scope.deadline_at = min(startup_scope.deadline_at, parent_scope.deadline_at)
                self._serve_ledger_write_jobs()
        finally:
            LEDGER_SCHEMA_STARTUP_SCOPE.reset(marker)

    def _serve_ledger_write_jobs(self):
        _ledger_writer_local.owner = self
        deferred_background = None
        try:
            if _ledger_writer_startup_test_hook is not None:
                _ledger_writer_startup_test_hook()
            with self.cross_process_write_lease():
                from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope as current_ledger_request_scope
                startup_scope = current_ledger_request_scope()
                self.connection = config.open_ledger_connection(
                    self.path, deadline_at=None if startup_scope is None else startup_scope.deadline_at)
            self.connection._ledger_writer_schema_keys = set()
            self.ready.set()
            stopping = False
            retry_background_at = 0.0
            while True:
                background_admitted = False
                job = None
                background_ready = (deferred_background is not None
                                    and time.monotonic() >= retry_background_at)
                if (self.jobs.empty() and (background_ready or
                        (deferred_background is None and not self.background_jobs.empty()))
                        and self.admission.acquire(blocking=False)):
                    try:
                        job = deferred_background or self.background_jobs.get_nowait()
                        deferred_background = None
                        background_admitted = True
                    except queue.Empty:
                        self.admission.release()
                if job is None:
                    if stopping and deferred_background is None and self.background_jobs.empty():
                        return
                    try:
                        job = self.jobs.get(timeout=min(self.idle_seconds, LEDGER_WRITER_BACKGROUND_POLL_SECONDS))
                    except queue.Empty:
                        if not self.admission.acquire(blocking=False):
                            continue
                        try:
                            with _ledger_writer_registry_lock:
                                if (self.jobs.empty() and deferred_background is None and self.background_jobs.empty()
                                        and time.monotonic() - self.last_activity >= self.idle_seconds):
                                    if self.connection is not None:
                                        self.connection.close()
                                    self.connection = None
                                    self.retired = True
                                    if _ledger_writer_registry.get(self.path) is self:
                                        del _ledger_writer_registry[self.path]
                                    return
                        finally:
                            self.admission.release()
                        continue
                    if job is None:
                        self.jobs.task_done()
                        stopping = True
                        continue
                callback, context, result = job
                callback_error = None
                def execute_deadline_write_job(callback=callback, background_admitted=background_admitted, result=result):
                    previous_timeout = None
                    _ledger_writer_local.background = background_admitted
                    try:
                        with self.cross_process_write_lease():
                            require_ledger_writer_request_live()
                            if self.connection is None:
                                from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope as current_ledger_request_scope
                                reopen_scope = current_ledger_request_scope()
                                self.connection = config.open_ledger_connection(
                                    self.path, deadline_at=None if reopen_scope is None else reopen_scope.deadline_at,
                                    **({"timeout": 0} if background_admitted else {}))
                                self.connection._ledger_writer_schema_keys = set()
                            if background_admitted:
                                previous_timeout = self.connection.execute("PRAGMA busy_timeout").fetchone()[0]
                                self.connection.execute("PRAGMA busy_timeout=0")
                            if not self.defer_commit:
                                self.connection._ledger_writer_transaction_aborted = False
                            if not background_admitted and not result.set_running_or_notify_cancel():
                                return None
                            value = callback()
                            if getattr(self.connection, "_ledger_writer_transaction_aborted", False):
                                abort_current_ledger_writer_transaction()
                            elif not self.defer_commit and self.connection.in_transaction:
                                self.connection.commit()
                            return value
                    except BaseException as exc:
                        try:
                            abort_current_ledger_writer_transaction()
                        except BaseException:
                            raise
                        raise exc
                    finally:
                        if (self.connection is not None and not self.defer_commit
                                and getattr(self.connection, "_ledger_writer_reset_pending", False)):
                            self.connection.close()
                            self.connection = None
                        if previous_timeout is not None and self.connection is not None:
                            self.connection.execute(f"PRAGMA busy_timeout={previous_timeout}")
                        _ledger_writer_local.background = False
                        self.last_activity = time.monotonic()
                try:
                    value = context.run(execute_deadline_write_job)
                except BaseException as exc:
                    callback_error = exc
                retryable = (background_admitted and
                             (isinstance(callback_error, BlockingIOError) or
                              (isinstance(callback_error, sqlite3.OperationalError) and
                               getattr(callback_error, "sqlite_errorcode", 0) & SQLITE_PRIMARY_ERROR_MASK == sqlite3.SQLITE_BUSY)))
                if background_admitted:
                    self.admission.release()
                    if retryable:
                        deferred_background = job
                        retry_background_at = time.monotonic() + LEDGER_WRITER_BACKGROUND_POLL_SECONDS
                        continue
                    self.background_jobs.task_done()
                else:
                    self.jobs.task_done()
                try:
                    if callback_error is not None:
                        result.set_exception(callback_error)
                    else:
                        result.set_result(value)
                except InvalidStateError:
                    # Shutdown may already have reported this unfinished job.
                    pass
        except BaseException as exc:
            # Startup failure must reach every admitted caller, never hang it.
            with _ledger_writer_registry_lock:
                self.failure = exc
                self.ready.set()
                if deferred_background is not None:
                    try:
                        deferred_background[2].set_exception(exc)
                    except InvalidStateError:
                        pass
                    self.background_jobs.task_done()
                if _ledger_writer_registry.get(self.path) is self:
                    del _ledger_writer_registry[self.path]
                for pending_queue in (self.jobs, self.background_jobs):
                    while True:
                        try:
                            pending = pending_queue.get_nowait()
                        except queue.Empty:
                            break
                        if pending is not None:
                            try:
                                pending[2].set_exception(exc)
                            except InvalidStateError:
                                pass
                        pending_queue.task_done()
        finally:
            if self.connection is not None:
                self.connection.close()
            _ledger_writer_local.owner = None
            if self.stopping:
                with _ledger_writer_registry_lock:
                    self.retired = True
                    if _ledger_writer_registry.get(self.path) is self:
                        del _ledger_writer_registry[self.path]

    @contextlib.contextmanager
    def cross_process_write_lease(self):
        """Hold OS admission until the complete transaction or maintenance scope ends.

        Owner admission serializes callers and its worker, allowing a bulk scope
        to retain the lease while nested queued jobs execute on that worker.
        Only acquisition binds a temporary operation scope: borrowed handles
        may outlive the ambient scope in which maintenance admitted them.
        """
        from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_serialized_write_scope as ledger_serialized_write_scope
        with ledger_serialized_write_scope():
            config.require_ledger_home_alignment(self.path)
            if self.write_lock_depth == 0:
                lock_path = pathlib.Path(self.path + LEDGER_WRITER_LOCK_SUFFIX)
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                self.write_lock_handle = lock_path.open("a")
                try:
                    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline
                    from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope as current_ledger_request_scope
                    scope = current_ledger_request_scope()
                    try:
                        while True:
                            require_ledger_writer_request_live()
                            try:
                                fcntl.flock(self.write_lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                                break
                            except BlockingIOError:
                                if getattr(_ledger_writer_local, "background", False):
                                    raise
                                time.sleep(max(0, scope.deadline_at - time.monotonic())
                                           / LEDGER_WRITER_DEADLINE_POLL_DIVISOR)
                    except LedgerQueryDeadline as contended_admission:
                        annotate_ledger_writer_lock_holder(contended_admission, lock_path)
                        raise
                    stamp_ledger_writer_lock_holder(lock_path)
                except BaseException:
                    self.write_lock_handle.close()
                    self.write_lock_handle = None
                    raise
            self.write_lock_depth += 1
        try:
            yield
        finally:
            self.write_lock_depth -= 1
            if self.write_lock_depth == 0:
                handle, self.write_lock_handle = self.write_lock_handle, None
                try:
                    try:
                        _ledger_writer_lock_holder_path(pathlib.Path(self.path + LEDGER_WRITER_LOCK_SUFFIX)).unlink(missing_ok=True)
                    except OSError:
                        pass  # Diagnostic cleanup must never prevent lease release.
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                finally:
                    handle.close()


@contextlib.contextmanager
def admit_live_ledger_writer(ledger_path):
    """Reserve a current owner without holding the registry across dispatch.

    Retirement and shutdown take admission before removing an owner. A caller
    that already fetched that owner retries after acquiring its admission.
    Registry lookup always releases its lock before waiting for admission.
    """
    if _ledger_writer_registry_pid != os.getpid():
        reset_inherited_ledger_writer_owners()
    from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope as current_ledger_request_scope
    scope = current_ledger_request_scope()
    startup_parent_scope = getattr(scope, "_ledger_writer_startup_parent", None)
    while True:
        require_ledger_writer_request_live()
        with deadline_ledger_writer_lock(_ledger_writer_registry_lock):
            owner = _ledger_writer_registry.get(ledger_path)
            if owner is None:
                owner = _LedgerWriteOwner(ledger_path, startup_parent_scope=startup_parent_scope)
                _ledger_writer_registry[ledger_path] = owner
                owner.thread.start()
        if owner.stopping:
            from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_admission_deadline
            deadline_at = resolve_ledger_admission_deadline()
            wait = LEDGER_WRITER_BACKGROUND_POLL_SECONDS
            if deadline_at is not None:
                wait = min(wait, max(0, deadline_at - time.monotonic()))
            owner.thread.join(timeout=wait)
            continue
        with deadline_ledger_writer_lock(owner.admission):
            if owner.retired or owner.stopping:
                continue
            try:
                yield owner
            finally:
                owner.last_activity = time.monotonic()
            return


def run_ledger_write(callback, path=None, *, deadline_at=None):
    """Apply evidence with an operation budget and transport cancellation."""
    return _run_admitted_ledger_write(callback, path, deadline_at=deadline_at)


def enqueue_ledger_write(callback, on_failure, path=None):
    """Queue a bounded background write without waiting for the writer."""
    if _ledger_writer_registry_pid != os.getpid():
        reset_inherited_ledger_writer_owners()
    ledger_path = os.path.realpath(os.fspath(path or config.db_path()))
    if not _ledger_writer_registry_lock.acquire(blocking=False):
        raise RuntimeError("ledger writer registry busy")
    try:
        owner = _ledger_writer_registry.get(ledger_path)
        if owner is None:
            owner = contextvars.Context().run(_LedgerWriteOwner, ledger_path)
            _ledger_writer_registry[ledger_path] = owner
            try:
                owner.thread.start()
            except BaseException:
                del _ledger_writer_registry[ledger_path]
                raise
        if owner.retired or owner.stopping or owner.failure is not None or not owner.thread.is_alive():
            raise RuntimeError("ledger writer unavailable") from owner.failure
        result = Future()

        def report_background_ledger_failure(completed):
            with owner.background_pending_lock:
                owner.background_pending.discard(completed)
            error = completed.exception()
            if error is not None:
                on_failure(error)

        result.add_done_callback(report_background_ledger_failure)
        with owner.background_pending_lock:
            owner.background_pending.add(result)
        try:
            owner.background_jobs.put_nowait((callback, contextvars.Context(), result))
        except BaseException:
            with owner.background_pending_lock:
                owner.background_pending.discard(result)
            raise
        owner.last_activity = time.monotonic()
    finally:
        _ledger_writer_registry_lock.release()


def request_deadline_precedes_writer_startup(parent_scope, startup_scope, deadline_at):
    """Whether the request's own limit, not the startup budget, bounds the wait for a starting writer."""
    if deadline_at is not None and deadline_at <= startup_scope.deadline_at:
        return True
    return parent_scope is not None and (
        parent_scope.deadline_s < config.LEDGER_STARTUP_BUDGET_S
        or (parent_scope.ledger_operation_budget and parent_scope.deadline_at <= startup_scope.deadline_at))


def _run_admitted_ledger_write(callback, path=None, *, deadline_at=None):
    """Synchronously apply one callback on the sole connection for this ledger."""
    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline, LedgerStartupDeadline
    from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope as current_ledger_request_scope
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_evidence_persistence_scope as ledger_evidence_persistence_scope
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_serialized_write_scope as ledger_serialized_write_scope

    def remaining_writer_deadline():
        request_scope = current_ledger_request_scope()
        request_scope.require_ledger_request_live()
        remaining = request_scope.deadline_at - time.monotonic()
        if remaining <= 0:
            raise LedgerQueryDeadline(request_scope.deadline_s)
        return remaining

    ledger_path = os.path.realpath(os.fspath(path or config.db_path()))
    if current_ledger_writer_connection(ledger_path) is not None:
        with ledger_serialized_write_scope(deadline_at=deadline_at):
            with isolate_nested_ledger_write(current_ledger_writer_connection(ledger_path)):
                return callback()
    # The caller's wait and the writer thread's lease poll race to raise this scope's
    # deadline; whichever wins, name the cross-process holder on the way out so a wedged
    # write says who held the lock. (The thread-side poll annotates too; the helper dedups.)
    writer_lock_path = pathlib.Path(ledger_path + LEDGER_WRITER_LOCK_SUFFIX)
    try:
        parent_scope = current_ledger_request_scope()
        with ledger_serialized_write_scope(deadline_at=deadline_at) as write_scope:
            write_scope._ledger_writer_startup_parent = parent_scope
            with admit_live_ledger_writer(ledger_path) as owner:
                startup_budget = config.LEDGER_STARTUP_BUDGET_S
                if parent_scope is not None:
                    startup_budget = min(startup_budget, parent_scope.deadline_s)
                with ledger_evidence_persistence_scope(
                        parent_scope=parent_scope, deadline_s=startup_budget) as startup_scope:
                    startup_deadline = startup_scope.deadline_at
                    if parent_scope is not None and parent_scope.ledger_operation_budget:
                        startup_deadline = min(startup_deadline, parent_scope.deadline_at)
                    if deadline_at is not None:
                        startup_deadline = min(startup_deadline, deadline_at)
                    ready_started = time.monotonic()
                    ready = owner.ready.wait(timeout=max(0, startup_deadline - ready_started))
                    startup_expiry = (
                        LedgerQueryDeadline(write_scope.deadline_s)
                        if request_deadline_precedes_writer_startup(parent_scope, startup_scope, deadline_at)
                        else LedgerStartupDeadline(startup_budget))
                    if not ready:
                        raise startup_expiry
                    write_scope.deadline_at += time.monotonic() - ready_started
                    if parent_scope is not None and parent_scope.ledger_operation_budget:
                        write_scope.deadline_at = min(write_scope.deadline_at, parent_scope.deadline_at)
                    if deadline_at is not None:
                        write_scope.deadline_at = min(write_scope.deadline_at, deadline_at)
                if isinstance(owner.failure, LedgerQueryDeadline):
                    # The writer's own startup clock can expire before this wait does.
                    raise startup_expiry from owner.failure
                if owner.failure is not None:
                    raise owner.failure
                if not owner.thread.is_alive():
                    raise RuntimeError("ledger writer stopped before admission")
                return _dispatch_admitted_ledger_write(owner, callback, remaining_writer_deadline)
    except LedgerQueryDeadline as contended_write:
        annotate_ledger_writer_lock_holder(contended_write, writer_lock_path)
        raise


def _dispatch_admitted_ledger_write(owner, callback, remaining_writer_deadline):
    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline
    from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope as current_ledger_request_scope
    request_scope = current_ledger_request_scope()
    result = Future()
    try:
        owner.jobs.put((callback, contextvars.copy_context(), result),
                       timeout=remaining_writer_deadline())
    except queue.Full as exc:
        raise LedgerQueryDeadline(request_scope.deadline_s) from exc

    def resolve_expired_ledger_write(deadline_error):
        if result.cancel():
            raise deadline_error
        try:
            return result.result(timeout=config.LEDGER_WRITE_IN_FLIGHT_OUTCOME_BUDGET_S)
        except FutureTimeoutError as outcome_error:
            if result.done():
                raise
            from spendguard.store.spend_search.ledger_read_contracts import LedgerWriteOutcomeUnknown
            raise LedgerWriteOutcomeUnknown(config.LEDGER_WRITE_IN_FLIGHT_OUTCOME_BUDGET_S) from outcome_error

    while True:
        try:
            remaining = remaining_writer_deadline()
        except BaseException as deadline_error:
            return resolve_expired_ledger_write(deadline_error)
        try:
            return result.result(timeout=remaining)
        except FutureTimeoutError:
            if result.done():
                raise
            if not owner.thread.is_alive():
                raise owner.failure or RuntimeError("ledger writer stopped with an unresolved write")


@contextlib.contextmanager
def exclusive_ledger_writer_connection(path=None):
    """Reserve the sole owner handle for bounded caller-driven maintenance.

    Admission excludes every queued callback. A barrier finishes earlier jobs
    before the caller borrows the connection; nested writer calls stay inline.
    """
    ledger_path = os.path.realpath(os.fspath(path or config.db_path()))
    if current_ledger_writer_connection(ledger_path) is not None:
        yield current_ledger_writer_connection(ledger_path)
        return
    with admit_live_ledger_writer(ledger_path) as owner:
        run_ledger_write(lambda: None, ledger_path)
        previous_owner = getattr(_ledger_writer_local, "owner", None)
        _ledger_writer_local.owner = owner
        try:
            with owner.cross_process_write_lease():
                yield owner.connection
        finally:
            try:
                if owner.connection is not None and not owner.defer_commit:
                    if getattr(owner.connection, "_ledger_writer_transaction_aborted", False):
                        abort_current_ledger_writer_transaction()
                    if getattr(owner.connection, "_ledger_writer_reset_pending", False):
                        owner.connection.close()
                        owner.connection = None
            finally:
                _ledger_writer_local.owner = previous_owner


@contextlib.contextmanager
def ledger_writer_bulk_transaction(path=None):
    """Reserve the writer through a caller-driven bulk transaction."""
    ledger_path = os.path.realpath(os.fspath(path or config.db_path()))
    bulk_scope_owns_final_commit = current_ledger_writer_connection(ledger_path) is None
    with exclusive_ledger_writer_connection(ledger_path) as connection:
        owner = _ledger_writer_local.owner
        previous_defer_commit = owner.defer_commit
        owner.defer_commit = True
        connection._ledger_bulk_commit_deferred = True
        bulk_token = _ledger_bulk_scope_path.set((ledger_path, connection))
        try:
            yield
            if bulk_scope_owns_final_commit and not previous_defer_commit:
                connection._ledger_bulk_commit_deferred = False
                require_ledger_writer_request_live()
                if getattr(connection, "_ledger_writer_transaction_aborted", False):
                    abort_current_ledger_writer_transaction()
                elif connection.in_transaction:
                    connection.commit()
        except BaseException:
            abort_current_ledger_writer_transaction()
            raise
        finally:
            _ledger_bulk_scope_path.reset(bulk_token)
            owner.defer_commit = previous_defer_commit
            connection._ledger_bulk_commit_deferred = previous_defer_commit
            if bulk_scope_owns_final_commit and not previous_defer_commit:
                connection._ledger_writer_transaction_aborted = False
                if getattr(connection, "_ledger_writer_reset_pending", False):
                    connection.close()
                    owner.connection = None


def close_ledger_writers():
    """Drain admitted writes and close owner handles (shutdown or fd recycling)."""
    with _ledger_writer_registry_lock:
        owners = list(_ledger_writer_registry.values())
    _, shutdown_drain_timeout_s = config.ledger_read_pool_settings()
    for owner in owners:
        with owner.admission:
            if owner.retired:
                continue
            with _ledger_writer_registry_lock:
                owner.stopping = True
            owner.jobs.put(None)
        if owner.thread is not threading.current_thread():
            owner.thread.join(timeout=shutdown_drain_timeout_s)
            if owner.thread.is_alive():
                with owner.background_pending_lock:
                    pending_background = tuple(owner.background_pending)
                for pending in pending_background:
                    try:
                        pending.set_exception(TimeoutError("ledger writer shutdown drain timed out"))
                    except InvalidStateError:
                        pass
                config.warn_once(
                    f"[spendguard] ledger writer shutdown drain timed out for {owner.path}; "
                    f"{owner.jobs.qsize() + owner.background_jobs.unfinished_tasks} queued job(s) remain undrained")
                continue
        with _ledger_writer_registry_lock:
            owner.retired = True
            if _ledger_writer_registry.get(owner.path) is owner:
                del _ledger_writer_registry[owner.path]



from spendguard.store.configuration import EXIT_PHASE_LEDGER_CLOSE, register_configured_package_exit_stop

register_configured_package_exit_stop("ledger_writer_close", EXIT_PHASE_LEDGER_CLOSE,
                                      lambda _deadline: close_ledger_writers(), persistent=True)


def _wire_run_ledger_write(write_thunk):
    # Late-bound on purpose: resolve the module global run_ledger_write at CALL time, not at wire
    # time, so a test (or any caller) that monkeypatches ledger_writer.run_ledger_write is honored
    # by the decorators exactly as it was before the decorators moved to the neutral leaf.
    return run_ledger_write(write_thunk)


def _wire_decorator_warn_once(message):
    config.warn_once(message)


def _wire_decorator_is_deliberate_stop(error):
    import spendguard.manage.admission.admission_accessors as gate
    return gate.resolve_is_deliberate_stop(error)


ledger_write_decorators.set_run_ledger_write_provider(_wire_run_ledger_write)
ledger_write_decorators.set_decorator_warn_once_provider(_wire_decorator_warn_once)
ledger_write_decorators.set_decorator_is_deliberate_stop_provider(
    _wire_decorator_is_deliberate_stop
)
ledger_writer_accessors.set_ledger_writer_accessors(
    current_ledger_writer_connection, run_ledger_write, deadline_ledger_writer_lock,
    abort_current_ledger_writer_transaction, ledger_connection_commit_deferred,
    require_ledger_writer_request_live, isolate_nested_ledger_write, config,
)
