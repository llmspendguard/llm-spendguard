"""Signal aggregation must bind the same instant as the call corpus stores."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-signal-since-call-io-timestamp-")
from contextlib import contextmanager
import datetime
import sqlite3
from unittest.mock import patch

import pytest

from spendguard import backfill, config, conv
from spendguard.egress import signal
from spendguard.store.spend_search.ledger_read import LedgerTimeBoundError

P17_BOUND_INSTANT = datetime.datetime(2026, 12, 10, 12, tzinfo=datetime.timezone.utc)
P17_CANONICAL = P17_BOUND_INSTANT.isoformat(timespec="seconds")
P17_INTENT = "p17_boundary_intent"
P17_MODEL = "p17_boundary_model"
P17_BATCH = "p17_boundary_batch"


@contextmanager
def signal_since_call_io_database():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE call_io (ts TEXT, intent TEXT, model TEXT, batch TEXT, "
                       "quality TEXT, in_tok INTEGER, out_tok INTEGER)")
    connection.execute("INSERT INTO call_io VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (P17_CANONICAL, P17_INTENT, P17_MODEL, P17_BATCH, None, 1, 1))
    earlier = (P17_BOUND_INSTANT - datetime.timedelta(seconds=1)).isoformat(timespec="seconds")
    connection.execute("INSERT INTO call_io VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (earlier, P17_INTENT, P17_MODEL, P17_BATCH, None, 1, 1))

    @contextmanager
    def isolated_signal_since_ledger(*_args, **_kwargs):
        yield connection

    try:
        with patch.object(config, "ledger_op", isolated_signal_since_ledger), \
             patch.object(backfill, "_openai_rows", return_value=[]), \
             patch.object(backfill, "_anthropic_rows", return_value=[]), \
             patch.object(conv, "batch_project_map", return_value={}), \
             patch.object(signal, "_cancelled_billed", return_value={}), \
             patch.object(signal, "cancellation_rows", return_value=[]):
            yield
    finally:
        connection.close()


def test_signal_since_call_io_canonical_instant_keeps_matching_row():
    with signal_since_call_io_database():
        assert [(row["intent"], row["calls"]) for row in signal.build_signals(P17_CANONICAL)] == [(P17_INTENT, 1)]


@pytest.mark.parametrize("bound", [P17_BOUND_INSTANT.timestamp(),
                                   P17_BOUND_INSTANT.astimezone(datetime.timezone(datetime.timedelta(hours=2)))])
def test_signal_since_call_io_normalizes_nonstring_instants(bound):
    """build_signals normalizes nonstring instants for call_io.ts."""
    with signal_since_call_io_database():
        assert signal.build_signals(bound) == signal.build_signals(P17_CANONICAL)


def test_signal_since_call_io_rounds_fractional_instant():
    """build_signals rounds fractional lower bounds for call_io.ts."""
    with signal_since_call_io_database():
        fractional = P17_BOUND_INSTANT.replace(microsecond=1)
        next_second = (P17_BOUND_INSTANT + datetime.timedelta(seconds=1)).isoformat(timespec="seconds")
        assert signal.build_signals(fractional) == signal.build_signals(next_second)


def test_signal_since_fractional_boundary_excludes_stored_second():
    with signal_since_call_io_database():
        assert signal.build_signals(P17_BOUND_INSTANT.replace(microsecond=1)) == []
        assert signal.build_signals(P17_BOUND_INSTANT)[0]["calls"] == 1


@pytest.mark.parametrize("bound", ["not-a-p17-time", datetime.datetime(2026, 12, 10), True, object()])
def test_signal_since_call_io_refuses_invalid_instant(bound):
    """build_signals refuses unsupported call_io.ts lower bounds."""
    with signal_since_call_io_database(), pytest.raises(LedgerTimeBoundError):
        signal.build_signals(bound)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "--noconftest", "-o", "addopts=", "-q", "--tb=short"]))
