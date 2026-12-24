"""SQLite-authorized request read deadlines for shared managed connections.

The SQLite parser supplies operation codes; no SQL text heuristics decide whether
a statement writes. Writes retain their transaction ownership and are never
registered for transport interruption.
"""
import sqlite3
import logging
import math
import threading
import time
import weakref
from contextlib import contextmanager
from collections import OrderedDict

from ... import config
from . import ledger_read
from .ledger_deadline_polling import LedgerDeadlinePolling

_REQUEST_CURSOR_WRITE_ACTIONS = frozenset((
    sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_CREATE_TEMP_INDEX, sqlite3.SQLITE_CREATE_TEMP_TABLE,
    sqlite3.SQLITE_CREATE_TEMP_TRIGGER, sqlite3.SQLITE_CREATE_TEMP_VIEW,
    sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_DROP_TEMP_INDEX, sqlite3.SQLITE_DROP_TEMP_TABLE,
    sqlite3.SQLITE_DROP_TEMP_TRIGGER, sqlite3.SQLITE_DROP_TEMP_VIEW,
    sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW,
    sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_REINDEX,
    sqlite3.SQLITE_ANALYZE, sqlite3.SQLITE_CREATE_VTABLE,
    sqlite3.SQLITE_DROP_VTABLE, sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH,
))
_MANAGED_READ_EXPIRY_THREAD_NAME = "spendguard-ledger-read-expiry"
_MANAGED_READ_EXPIRY_LOG = logging.getLogger(__name__)
MANAGED_READ_EXPIRY_DEFERRED_LOG_MESSAGE = "Ledger read expiry deferred: connection busy; retry scheduled"
MANAGED_READ_CLEANUP_COMPLETE = "released"
MANAGED_READ_CLEANUP_DEFERRED = "deferred_connection_busy"
MANAGED_STATEMENT_FACT_CACHE_CAPACITY = 128
_MANAGED_TRANSACTION_CONTROL_ACTIONS = frozenset((sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT))


@contextmanager
def admit_managed_cursor_step_lock(step_lock, *, retained_deadline=None):
    """Bound contention without cancelling uncontended parser-proven writes.

    Read cancellation is checked after SQLite supplies statement facts. Existing
    write ownership must survive transport cancellation when no wait is needed.
    """
    if step_lock.acquire(blocking=False):
        try:
            yield
        finally:
            step_lock.release()
    else:
        from ...ledger_writer import deadline_ledger_writer_lock
        with deadline_ledger_writer_lock(step_lock, deadline_at=retained_deadline):
            yield


class ManagedStatementParserFactsCoordinator:
    """Retain bounded parser facts without flushing SQLite's statement cache on hits."""

    def __init__(self, connection):
        self.connection_ref = weakref.ref(connection)
        self.statement_facts = OrderedDict()
        self.active_state = None
        self.parser_started = False
        self.user_authorizer = getattr(connection, "_ledger_authorizer", None)
        self.authorizer_router = self.authorize_managed_statement_facts
        sqlite3.Connection.set_authorizer(connection, self.authorizer_router)

    def authorize_managed_statement_facts(self, action, first, second, database, source):
        connection = self.connection_ref()
        state = self.active_state
        if (state is not None and not self.parser_started
                and action not in _MANAGED_TRANSACTION_CONTROL_ACTIONS):
            # SQLite reparses cached statements after schema changes. Replace
            # the old fact with this compilation's complete parser evidence.
            # Implicit BEGIN can be authorized for a cached INSERT without
            # reparsing that INSERT, so transaction callbacks cannot reset it.
            self.parser_started = True
            state.writes = False
        if action in _REQUEST_CURSOR_WRITE_ACTIONS or action == sqlite3.SQLITE_SAVEPOINT:
            if state is not None:
                state.writes = True
            # A caller-owned savepoint must survive read-cursor cleanup; BEGIN
            # alone remains eligible for rollback when a read deadline expires.
            connection._ledger_transaction_has_writes = True
        if self.user_authorizer is not None:
            return self.user_authorizer(action, first, second, database, source)
        return sqlite3.SQLITE_OK

    def prepare_managed_statement_facts(self, state, sql):
        self.active_state = state
        self.parser_started = False
        if sql not in self.statement_facts:
            # A metadata miss may still hit SQLite's own cache after eviction.
            # Force parser evidence before allowing that statement to execute.
            sqlite3.Connection.set_authorizer(self.connection_ref(), self.authorizer_router)
        else:
            state.writes = self.statement_facts[sql]
            self.statement_facts.move_to_end(sql)
            if state.writes:
                self.connection_ref()._ledger_transaction_has_writes = True

    def finish_managed_statement_facts(self, state, sql, succeeded, previous_parser_context):
        self.active_state, self.parser_started = previous_parser_context
        if not succeeded:
            self.statement_facts.pop(sql, None)
            return
        self.statement_facts[sql] = state.writes
        self.statement_facts.move_to_end(sql)
        while len(self.statement_facts) > MANAGED_STATEMENT_FACT_CACHE_CAPACITY:
            self.statement_facts.popitem(last=False)

    def replace_managed_user_authorizer(self, authorizer_callback):
        self.user_authorizer = authorizer_callback
        self.statement_facts.clear()
        return sqlite3.Connection.set_authorizer(self.connection_ref(), self.authorizer_router)


class ManagedReadExpiryCoordinator:
    """Own the process expiry worker and its weak cursor registrations."""

    def __init__(self):
        self.condition = threading.Condition()
        self.states = weakref.WeakSet()
        self.worker = None
        self.stopping = False


_DEFAULT_MANAGED_READ_EXPIRY_COORDINATOR = ManagedReadExpiryCoordinator()


def _reset_managed_read_expiry_in_child():
    global _DEFAULT_MANAGED_READ_EXPIRY_COORDINATOR
    _DEFAULT_MANAGED_READ_EXPIRY_COORDINATOR = ManagedReadExpiryCoordinator()


if hasattr(config.os, "register_at_fork"):
    config.os.register_at_fork(after_in_child=_reset_managed_read_expiry_in_child)


def _sweep_managed_read_deadlines(coordinator):
    """One process worker releases idle snapshots without queuing behind writers."""
    while True:
        with coordinator.condition:
            if coordinator.stopping:
                coordinator.worker = None
                return
            states = tuple(coordinator.states)
            if not states:
                coordinator.condition.wait()
                continue
        now = time.monotonic()
        for state in states:
            if state.scope is not None and now >= state.operation_deadline_at:
                state.read_deadline_expired = True
                outcome = state.release_idle_managed_request_cursor()
                if outcome == MANAGED_READ_CLEANUP_DEFERRED:
                    # Keep the registration: another sweep must retry after the
                    # unrelated connection owner releases the stepping lock.
                    with coordinator.condition:
                        coordinator.states.add(state)
        with coordinator.condition:
            if coordinator.stopping:
                coordinator.worker = None
                return
            coordinator.condition.wait(config.LEDGER_REQUEST_DISCONNECT_POLL_S)


def stop_managed_read_expiry_worker(deadline=None):
    """Wake the sweeper and bound any in-progress SQLite cleanup."""
    coordinator = _DEFAULT_MANAGED_READ_EXPIRY_COORDINATOR
    with coordinator.condition:
        coordinator.stopping = True
        worker = coordinator.worker
        coordinator.condition.notify_all()
    from spendguard.store.configuration import join_package_exit_thread
    join_package_exit_thread(worker, deadline)


from spendguard.store.configuration import EXIT_PHASE_LEDGER_WORKERS, register_configured_package_exit_stop

register_configured_package_exit_stop("managed_read_expiry", EXIT_PHASE_LEDGER_WORKERS,
                                      stop_managed_read_expiry_worker, persistent=True)


def _register_managed_read_expiry(state, coordinator):
    with coordinator.condition:
        if coordinator.stopping:
            # After the interpreter-exit stop, a late exit hook must not restart
            # a worker that can no longer be joined before finalization.
            return
        coordinator.states.add(state)
        if coordinator.worker is None:
            coordinator.worker = threading.Thread(
                target=_sweep_managed_read_deadlines, args=(coordinator,),
                name=_MANAGED_READ_EXPIRY_THREAD_NAME, daemon=True)
            coordinator.worker.start()
        coordinator.condition.notify()


class ManagedRequestCursorState:
    """Own one cursor's stepping lock, parser facts and request registration."""

    def __init__(self, cursor, expiry_coordinator=None):
        if expiry_coordinator is None:
            expiry_coordinator = _DEFAULT_MANAGED_READ_EXPIRY_COORDINATOR
        self.expiry_coordinator = expiry_coordinator
        self._managed_cursor_ref = weakref.ref(cursor)
        connection = cursor.connection
        if not hasattr(connection, "_ledger_request_step_lock"):
            connection._ledger_request_step_lock = threading.RLock()
        self.step_lock = connection._ledger_request_step_lock
        with admit_managed_cursor_step_lock(self.step_lock):
            if not hasattr(connection, "_ledger_statement_parser_facts"):
                connection._ledger_statement_parser_facts = ManagedStatementParserFactsCoordinator(connection)
            self.statement_parser_facts = connection._ledger_statement_parser_facts
        self.scope = None
        self.writes = False
        self.abort_error = None
        self.operation_deadline_at = None
        self.read_deadline_expired = False
        self.deadline_duration_s = None
        self.expiry_cleanup_outcome = None
        self.deadline_polling = None

    @property
    def _request_cursor_referent(self):
        return self._managed_cursor_ref()

    def release_idle_managed_request_cursor(self):
        if not self.step_lock.acquire(blocking=False):
            if self.expiry_cleanup_outcome != MANAGED_READ_CLEANUP_DEFERRED:
                _MANAGED_READ_EXPIRY_LOG.debug(MANAGED_READ_EXPIRY_DEFERRED_LOG_MESSAGE)
            self.expiry_cleanup_outcome = MANAGED_READ_CLEANUP_DEFERRED
            return self.expiry_cleanup_outcome
        try:
            self.dispose_managed_request_cursor()
            self.expiry_cleanup_outcome = MANAGED_READ_CLEANUP_COMPLETE
            return self.expiry_cleanup_outcome
        finally:
            self.step_lock.release()

    def dispose_managed_request_cursor(self):
        scope, self.scope = self.scope, None
        if scope is None:
            return
        with self.expiry_coordinator.condition:
            self.expiry_coordinator.states.discard(self)
        if self._request_cursor_referent is None:
            return
        connection = self._request_cursor_referent.connection
        scope.release_request_read_cursor(self._request_cursor_referent)
        try:
            sqlite3.Cursor.close(self._request_cursor_referent)
            transaction_open = connection.in_transaction
        except sqlite3.ProgrammingError:
            return  # an owned bounded reader already closed this connection
        # Only a parser-proven read-only explicit transaction can be rolled back.
        if transaction_open and not getattr(connection, "_ledger_transaction_has_writes", True):
            previous_progress, previous_interval = (
                getattr(connection, "_ledger_active_managed_progress", None)
                or getattr(connection, "_ledger_progress", (None, 0)))
            sqlite3.Connection.set_progress_handler(connection, None, 0)
            try:
                sqlite3.Connection.rollback(connection)
            finally:
                sqlite3.Connection.set_progress_handler(connection, previous_progress, previous_interval)

    def dispatch_managed_request_cursor_step(self, operation, *args, **kwargs):
        cursor = self._request_cursor_referent
        connection = cursor.connection
        if getattr(connection, "_ledger_owned_read_deadline", False):
            return operation(cursor, *args, **kwargs)
        preparing = operation in (sqlite3.Cursor.execute, sqlite3.Cursor.executemany,
                                  sqlite3.Cursor.executescript)
        retained_deadline = None if preparing or self.scope is None else self.scope.deadline_at
        with admit_managed_cursor_step_lock(self.step_lock, retained_deadline=retained_deadline):
            scope = (None if preparing else self.scope) or ledger_read.current_ledger_request_scope()
            scope_deadline_s = config.LEDGER_QUERY_DEADLINE_S if scope is None else scope.deadline_s
            if scope is None:
                if operation is sqlite3.Cursor.executescript:
                    return operation(cursor, *args, **kwargs)
                if not math.isfinite(scope_deadline_s) or scope_deadline_s <= 0:
                    raise ledger_read.LedgerQueryDeadline(scope_deadline_s)

            def acquire_managed_statement_read_scope():
                nonlocal scope
                if scope is None or not scope.ledger_operation_budget:
                    scope = ledger_read.LedgerRequestReadScope(
                        scope_deadline_s, parent_scope=scope, ledger_operation_budget=True)
                    scope.deadline_at = min(scope.deadline_at, self.operation_deadline_at)
                scope.require_ledger_request_live()
                if time.monotonic() >= self.operation_deadline_at:
                    raise ledger_read.LedgerQueryDeadline(scope.deadline_s)

            if operation is sqlite3.Cursor.executescript:
                raise ledger_read.LedgerReadError("Request scripts require separately owned bounded statements")
            if preparing or self.operation_deadline_at is None:
                self.operation_deadline_at = time.monotonic() + scope_deadline_s
            if preparing:
                self.deadline_duration_s = scope_deadline_s
                self.read_deadline_expired = False
                self.deadline_polling = None
                if self.scope is not None:
                    self.scope.release_request_read_cursor(cursor)
                    self.scope = None
                self.writes = False
                if not connection.in_transaction:
                    connection._ledger_transaction_has_writes = False
                elif not hasattr(connection, "_ledger_transaction_has_writes"):
                    connection._ledger_transaction_has_writes = True
            self.operation_deadline_at = ledger_read.intersect_ledger_operation_deadlines(
                self.operation_deadline_at, ledger_read.current_ledger_request_scope(), scope)
            self.abort_error = None
            if self.read_deadline_expired:
                raise ledger_read.LedgerQueryDeadline(self.deadline_duration_s)
            previous_progress, previous_interval = getattr(connection, "_ledger_progress", (None, 0))
            previous_managed_progress = getattr(connection, "_ledger_active_managed_progress", None)
            if self.deadline_polling is None:
                self.deadline_polling = LedgerDeadlinePolling(
                    self.operation_deadline_at, time.monotonic())
            interval = self.deadline_polling.interval
            if previous_progress is not None and previous_interval > 0:
                interval = min(interval, previous_interval)
            progress_instructions = 0
            registered = False

            def enforce_request_cursor_progress():
                nonlocal registered, progress_instructions, interval
                if not self.writes:
                    try:
                        acquire_managed_statement_read_scope()
                        if not registered:
                            scope.register_request_read_connection(connection)
                            registered = True
                    except ledger_read.LedgerReadError as error:
                        self.abort_error = error
                        return True
                completed_interval = interval
                if not self.writes:
                    self.deadline_polling.interval = completed_interval
                    next_interval = self.deadline_polling.advance_ledger_deadline_poll(time.monotonic())
                    if previous_progress is not None and previous_interval > 0:
                        next_interval = min(next_interval, previous_interval)
                    if next_interval != interval:
                        interval = next_interval
                        sqlite3.Connection.set_progress_handler(connection, enforce_request_cursor_progress, interval)
                        connection._ledger_active_managed_progress = (enforce_request_cursor_progress, interval)
                if previous_progress is not None:
                    progress_instructions += completed_interval
                    if progress_instructions >= previous_interval:
                        progress_instructions = 0
                        return previous_progress()
                return False

            statement_succeeded = False
            statement_sql = args[0] if args else kwargs.get("sql")
            previous_parser_context = (
                self.statement_parser_facts.active_state,
                self.statement_parser_facts.parser_started,
            ) if preparing else None
            try:
                if preparing:
                    self.statement_parser_facts.prepare_managed_statement_facts(self, statement_sql)
                self.deadline_polling.sampled_at = time.monotonic()
                sqlite3.Connection.set_progress_handler(connection, enforce_request_cursor_progress, interval)
                connection._ledger_active_managed_progress = (enforce_request_cursor_progress, interval)
                result = operation(cursor, *args, **kwargs)
                if not self.writes:
                    acquire_managed_statement_read_scope()
                    if cursor.description is not None and self.scope is None:
                        # Registration lasts for the statement, including idle time
                        # between fetches. Re-registering on every row wakes the
                        # sweeper and contends on both registries without changing
                        # its deadline or cancellation ownership.
                        self.scope = scope
                        scope.register_request_read_cursor(cursor)
                        _register_managed_read_expiry(self, self.expiry_coordinator)
                statement_succeeded = True
                return result
            except BaseException as error:
                if not self.writes:
                    try:
                        acquire_managed_statement_read_scope()
                    finally:
                        self.scope = scope
                        self.dispose_managed_request_cursor()
                if self.abort_error is not None:
                    raise self.abort_error from error
                raise
            finally:
                if registered:
                    scope.release_request_read_connection(connection)
                restore_progress, restore_interval = (
                    previous_managed_progress if previous_managed_progress is not None
                    else (previous_progress, previous_interval))
                sqlite3.Connection.set_progress_handler(connection, restore_progress, restore_interval)
                connection._ledger_active_managed_progress = previous_managed_progress
                if preparing:
                    self.statement_parser_facts.finish_managed_statement_facts(
                        self, statement_sql, statement_succeeded, previous_parser_context)


from . import ledger_request_cursor_accessors

ledger_request_cursor_accessors.set_managed_request_cursor_factory(ManagedRequestCursorState)
