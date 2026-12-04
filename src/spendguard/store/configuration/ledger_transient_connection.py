"""Accounting for unpooled SQLite maintenance connections."""

import sqlite3
import threading
from functools import partialmethod


_RAW_LEDGER_COUNT_LOCK = threading.Lock()
_RAW_LEDGER_CONNECTIONS = 0


class _TransientRawLedgerConnection(sqlite3.Connection):
    """Count raw maintenance handles without taking managed admission slots."""

    def _close_transient_raw_connection(self):
        global _RAW_LEDGER_CONNECTIONS
        if not getattr(self, "_raw_ledger_closed", False):
            super().close()
            with _RAW_LEDGER_COUNT_LOCK:
                _RAW_LEDGER_CONNECTIONS -= 1
            self._raw_ledger_closed = True

    close = partialmethod(_close_transient_raw_connection)


def open_transient_raw_ledger_connection(target, **options):
    """Open a counted raw SQLite connection for maintenance and rollup work."""
    global _RAW_LEDGER_CONNECTIONS
    with _RAW_LEDGER_COUNT_LOCK:
        _RAW_LEDGER_CONNECTIONS += 1
    try:
        return sqlite3.connect(target, factory=_TransientRawLedgerConnection, **options)
    except BaseException:
        with _RAW_LEDGER_COUNT_LOCK:
            _RAW_LEDGER_CONNECTIONS -= 1
        raise


def count_transient_raw_ledger_connections():
    """Snapshot the number of unpooled raw ledger handles."""
    with _RAW_LEDGER_COUNT_LOCK:
        return _RAW_LEDGER_CONNECTIONS
