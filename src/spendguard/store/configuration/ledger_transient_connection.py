"""Accounting for unpooled SQLite maintenance connections."""

import os
import sqlite3
import threading
import weakref
from collections import deque
from functools import partial, partialmethod
from pathlib import Path
from urllib.parse import unquote, urlsplit


_RAW_LEDGER_COUNT_LOCK = threading.RLock()
_LEDGER_COMBINED_COUNTS = {}
_LEDGER_HIGH_WATER = {}
_RAW_LEDGER_CONNECTIONS = {}
_RAW_LEDGER_GENERATION = object()
_PENDING_TRANSIENT_RELEASES = deque()
_PENDING_COMBINED_DELTAS = deque()
COMPRESSED_READ_DEBUG_ENV = "SPENDGUARD_DEBUG_COMPRESSED_READS"


def compressed_read_debug_enabled():
    return os.environ.get(COMPRESSED_READ_DEBUG_ENV) == "1"


def _apply_transient_ledger_release(generation, path):
    if generation is _RAW_LEDGER_GENERATION:
        _RAW_LEDGER_CONNECTIONS[path] -= 1
        update_ledger_combined_count(path, -1)
        if not _RAW_LEDGER_CONNECTIONS[path]:
            del _RAW_LEDGER_CONNECTIONS[path]


def _drain_transient_ledger_releases():
    """Drain deferred callbacks while holding the leaf-only accounting lock."""
    while _PENDING_TRANSIENT_RELEASES:
        _apply_transient_ledger_release(*_PENDING_TRANSIENT_RELEASES.popleft())


def _apply_ledger_combined_delta(path, delta):
    count = _LEDGER_COMBINED_COUNTS.get(path, 0) + delta
    if count:
        _LEDGER_COMBINED_COUNTS[path] = count
        _LEDGER_HIGH_WATER[path] = max(_LEDGER_HIGH_WATER.get(path, 0), count)
    else:
        _LEDGER_COMBINED_COUNTS.pop(path, None)
        _LEDGER_HIGH_WATER.pop(path, None)


def update_ledger_combined_count(path, delta):
    """Queue accounting without adding a lock to managed admission or close."""
    _PENDING_COMBINED_DELTAS.append((path, delta))


def _drain_combined_ledger_deltas():
    while _PENDING_COMBINED_DELTAS:
        _apply_ledger_combined_delta(*_PENDING_COMBINED_DELTAS.popleft())


def ledger_combined_high_water(path):
    with _RAW_LEDGER_COUNT_LOCK:
        _drain_transient_ledger_releases()
        _drain_combined_ledger_deltas()
        return _LEDGER_HIGH_WATER.get(path, 0)


def _release_transient_raw_ledger_count(generation, path):
    # deque.append is atomic on CPython; finalizers never wait on another thread.
    _PENDING_TRANSIENT_RELEASES.append((generation, path))


def _reset_transient_raw_ledger_after_fork():
    global _RAW_LEDGER_COUNT_LOCK, _RAW_LEDGER_CONNECTIONS, _RAW_LEDGER_GENERATION
    global _LEDGER_COMBINED_COUNTS, _LEDGER_HIGH_WATER, _PENDING_TRANSIENT_RELEASES, _PENDING_COMBINED_DELTAS
    _RAW_LEDGER_COUNT_LOCK = threading.RLock()
    _PENDING_TRANSIENT_RELEASES = deque()
    _PENDING_COMBINED_DELTAS = deque()
    _RAW_LEDGER_CONNECTIONS = {}
    _LEDGER_COMBINED_COUNTS = {}
    _LEDGER_HIGH_WATER = {}
    _RAW_LEDGER_GENERATION = object()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reset_transient_raw_ledger_after_fork)


class _TransientRawLedgerConnection(sqlite3.Connection):
    """Count raw maintenance handles without taking managed admission slots."""

    def _close_transient_raw_connection(self):
        super().close()
        self._raw_ledger_finalizer()

    close = partialmethod(_close_transient_raw_connection)

    def _set_transient_guarded_authorizer(self, authorizer_callback):
        if getattr(self, "_compressed_read_guard_enabled", False):
            from spendguard.store.call_corpus import authorize_compressed_text_read
            authorizer_callback = partial(authorize_compressed_text_read, weakref.ref(self), authorizer_callback)
            self._compressed_guard_authorizer = authorizer_callback
        return sqlite3.Connection.set_authorizer(self, authorizer_callback)

    set_authorizer = partialmethod(_set_transient_guarded_authorizer)

    def _set_transient_guarded_trace_callback(self, trace_callback):
        self._compressed_user_trace_callback = trace_callback
        if getattr(self, "_compressed_read_guard_enabled", False):
            from spendguard.store.call_corpus import trace_compressed_statement_execution
            trace_callback = partial(trace_compressed_statement_execution, weakref.ref(self), trace_callback)
        return sqlite3.Connection.set_trace_callback(self, trace_callback)

    set_trace_callback = partialmethod(_set_transient_guarded_trace_callback)


def _resolve_transient_raw_ledger_path(target, *, uri=False):
    target = os.fsdecode(target)
    if uri and target.startswith("file:"):
        target = unquote(urlsplit(target).path)
    return Path(target).resolve()


def open_transient_raw_ledger_connection(target, **options):
    """Open a counted raw SQLite connection for maintenance and rollup work."""
    global _RAW_LEDGER_CONNECTIONS
    path = _resolve_transient_raw_ledger_path(target, uri=options.get("uri", False))
    debug_compressed_reads = compressed_read_debug_enabled()
    connection = sqlite3.connect(target, factory=_TransientRawLedgerConnection, **options)
    if debug_compressed_reads:
        connection._compressed_read_guard_enabled = True
        connection._compressed_read_violations = []
        connection._compressed_guard_reauthorize = False
        connection.set_authorizer(None)
        connection.set_trace_callback(getattr(connection, "_compressed_user_trace_callback", None))
    try:
        connection._raw_ledger_finalizer = weakref.finalize(
            connection, _release_transient_raw_ledger_count, _RAW_LEDGER_GENERATION, path)
    except BaseException:
        sqlite3.Connection.close(connection)
        raise
    with _RAW_LEDGER_COUNT_LOCK:
        _drain_transient_ledger_releases()
        _RAW_LEDGER_CONNECTIONS[path] = _RAW_LEDGER_CONNECTIONS.get(path, 0) + 1
        update_ledger_combined_count(path, 1)
    return connection


def count_transient_raw_ledger_connections(path=None):
    """Snapshot the number of unpooled raw ledger handles."""
    with _RAW_LEDGER_COUNT_LOCK:
        _drain_transient_ledger_releases()
        return (sum(_RAW_LEDGER_CONNECTIONS.values()) if path is None
                else _RAW_LEDGER_CONNECTIONS.get(Path(path).resolve(), 0))
