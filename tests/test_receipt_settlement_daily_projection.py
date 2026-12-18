"""The settlement projection includes calls-only days and repairs corrections."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.store.reference_data import NANO_USD_PER_USD
from spendguard.store.money_ledger import ledger_receipt_settlement_rollup as settlement
from spendguard.store.money_ledger import ledger_writer_accessors
from spendguard.store.money_ledger import require_ready_receipt_rollups
from spendguard.store.spend_search.ledger_read import _read_incomplete_settlement_totals
from spendguard.store.spend_search.call_time_disclosure import get_call_time_disclosure

SETTLEMENT_TEST_BOUNDARY = "2026-10-04"
SETTLEMENT_TEST_DAYS = ("2026-10-01", "2026-10-02", "2026-10-03")
SETTLEMENT_TEST_PROJECT = "settlement-fixture-project"
SETTLEMENT_TEST_DEADLINE_SECONDS = 30
SETTLEMENT_PARITY_CALL_COUNT = 5000
SETTLEMENT_PARITY_PROJECT_COUNT = 7
SETTLEMENT_PARITY_COMPLETE_PERIOD = 5


def test_settlement_projection_resumes_and_repairs_calls_only_days():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE rollup_cache_state (singleton INTEGER PRIMARY KEY, closed_day_change_counter INTEGER)")
    connection.execute("INSERT INTO rollup_cache_state VALUES (1, 0)")
    connection.execute("CREATE TABLE calls (ts TEXT, project TEXT, settlement_complete INTEGER, input_cost_floor_nano INTEGER)")
    connection.executemany("INSERT INTO calls VALUES (?, ?, 0, ?)",
                           [(day, SETTLEMENT_TEST_PROJECT, index + 1)
                            for index, day in enumerate(SETTLEMENT_TEST_DAYS)])
    connection.commit()
    context = SimpleNamespace(db_path=":memory:", _daily_rollup_money_columns={})

    def run_write(operation, *args, **kwargs):
        result = operation()
        connection.commit()
        return result

    with patch.object(ledger_writer_accessors, "resolve_active_ledger_writer_connection", return_value=connection), \
            patch.object(ledger_writer_accessors, "run_wired_ledger_write", side_effect=run_write):
        deadline = time.monotonic() + SETTLEMENT_TEST_DEADLINE_SECONDS
        assert not settlement.maintain_receipt_settlement_rollup(context, SETTLEMENT_TEST_BOUNDARY, deadline, 1)
        assert not settlement.receipt_settlement_rollup_ready(connection, SETTLEMENT_TEST_BOUNDARY)
        while not settlement.maintain_receipt_settlement_rollup(context, SETTLEMENT_TEST_BOUNDARY, deadline, 1):
            assert time.monotonic() < deadline
        assert settlement.receipt_settlement_rollup_ready(connection, SETTLEMENT_TEST_BOUNDARY)
        result = settlement.read_receipt_settlement_rollup(connection, SETTLEMENT_TEST_DAYS[0],
                                                           SETTLEMENT_TEST_PROJECT, SETTLEMENT_TEST_BOUNDARY)
        assert result == {"n": 3, "input_cost_floor": 6 / NANO_USD_PER_USD}
        connection.execute(f"UPDATE {settlement.RECEIPT_SETTLEMENT_STATE_TABLE} SET frontier=?", (datetime.now(timezone.utc).date().isoformat(),))
        statements = []
        connection.set_trace_callback(statements.append)
        with require_ready_receipt_rollups():
            via_receipt = _read_incomplete_settlement_totals(connection, SETTLEMENT_TEST_DAYS[0], SETTLEMENT_TEST_PROJECT)
        connection.set_trace_callback(None)
        assert via_receipt == result
        midnight = SETTLEMENT_TEST_BOUNDARY + "T00:00:00+00:00"
        connection.execute("INSERT INTO calls VALUES (?, ?, 0, ?)",
                           (SETTLEMENT_TEST_BOUNDARY, SETTLEMENT_TEST_PROJECT, 1))
        with patch("spendguard.store.money_ledger.reporting_rollup_open_day", return_value=SETTLEMENT_TEST_BOUNDARY):
            direct = _read_incomplete_settlement_totals(connection, midnight, SETTLEMENT_TEST_PROJECT)
            with require_ready_receipt_rollups():
                projected = _read_incomplete_settlement_totals(connection, midnight, SETTLEMENT_TEST_PROJECT)
        assert projected == direct == {"n": 1, "input_cost_floor": 1 / NANO_USD_PER_USD}
        assert get_call_time_disclosure(projected) == get_call_time_disclosure(direct)
        connection.execute("DELETE FROM calls WHERE ts=?", (SETTLEMENT_TEST_BOUNDARY,))
        call_reads = [sql for sql in statements if "FROM calls" in sql and "COUNT(*)" in sql]
        assert len(call_reads) == 1 and "ts>=" in call_reads[0] and SETTLEMENT_TEST_BOUNDARY <= call_reads[0].split("ts>=", 1)[1].strip(" '")[:10]
        # A disposable projection may be pruned independently of its state.
        connection.execute(f"DROP TABLE {settlement.RECEIPT_SETTLEMENT_TABLE}")
        connection.commit()
        assert not settlement.receipt_settlement_rollup_ready(connection, SETTLEMENT_TEST_BOUNDARY)
        assert not settlement.maintain_receipt_settlement_rollup(context, SETTLEMENT_TEST_BOUNDARY, deadline, 1)
        while not settlement.maintain_receipt_settlement_rollup(context, SETTLEMENT_TEST_BOUNDARY, deadline, 1):
            assert time.monotonic() < deadline
        assert settlement.read_receipt_settlement_rollup(
            connection, SETTLEMENT_TEST_DAYS[0], SETTLEMENT_TEST_PROJECT, SETTLEMENT_TEST_BOUNDARY) == result
        before = connection.execute("SELECT closed_day_change_counter FROM rollup_cache_state").fetchone()[0]
        connection.execute("UPDATE calls SET settlement_complete=1 WHERE ts=?", (SETTLEMENT_TEST_DAYS[1],))
        connection.commit()
        assert not settlement.receipt_settlement_rollup_ready(connection, SETTLEMENT_TEST_BOUNDARY)
        try:
            settlement.read_receipt_settlement_rollup(connection, SETTLEMENT_TEST_DAYS[0], SETTLEMENT_TEST_PROJECT, SETTLEMENT_TEST_BOUNDARY)
        except settlement.ReceiptRollupNotReady as error:
            assert SETTLEMENT_TEST_DAYS[1] in str(error)
        else:
            raise AssertionError("dirty settlement day was read")
        while not settlement.maintain_receipt_settlement_rollup(context, SETTLEMENT_TEST_BOUNDARY, deadline, 1):
            assert time.monotonic() < deadline
        result = settlement.read_receipt_settlement_rollup(connection, SETTLEMENT_TEST_DAYS[0],
                                                           SETTLEMENT_TEST_PROJECT, SETTLEMENT_TEST_BOUNDARY)
        assert result == {"n": 2, "input_cost_floor": 4 / NANO_USD_PER_USD}
        assert connection.execute("SELECT closed_day_change_counter FROM rollup_cache_state").fetchone()[0] > before
        try:
            settlement.read_receipt_settlement_rollup(connection, SETTLEMENT_TEST_DAYS[0] + "T12:00:00", SETTLEMENT_TEST_PROJECT, SETTLEMENT_TEST_BOUNDARY)
        except settlement.ReceiptRollupNotReady as error:
            assert SETTLEMENT_TEST_DAYS[0] in str(error)
        else:
            raise AssertionError("partial closed settlement day was read")
    connection.close()


def test_settlement_projection_matches_each_project_day_at_scale():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE rollup_cache_state (singleton INTEGER PRIMARY KEY, closed_day_change_counter INTEGER)")
    connection.execute("INSERT INTO rollup_cache_state VALUES (1, 0)")
    connection.execute("CREATE TABLE calls (ts TEXT, project TEXT, settlement_complete INTEGER, input_cost_floor_nano INTEGER)")
    connection.executemany(
        "INSERT INTO calls VALUES (?, ?, ?, ?)",
        ((SETTLEMENT_TEST_DAYS[index % len(SETTLEMENT_TEST_DAYS)],
          f"project-{(index // len(SETTLEMENT_TEST_DAYS)) % SETTLEMENT_PARITY_PROJECT_COUNT}",
          int(index % SETTLEMENT_PARITY_COMPLETE_PERIOD == 0), index)
         for index in range(SETTLEMENT_PARITY_CALL_COUNT)))
    connection.commit()
    context = SimpleNamespace(db_path=":memory:", _daily_rollup_money_columns={})

    def settlement_parity_write(operation, *args, **kwargs):
        result = operation()
        connection.commit()
        return result

    try:
        with patch.object(ledger_writer_accessors, "resolve_active_ledger_writer_connection", return_value=connection), \
                patch.object(ledger_writer_accessors, "run_wired_ledger_write", side_effect=settlement_parity_write):
            deadline = time.monotonic() + SETTLEMENT_TEST_DEADLINE_SECONDS
            while not settlement.maintain_receipt_settlement_rollup(context, SETTLEMENT_TEST_BOUNDARY, deadline, 1):
                assert time.monotonic() < deadline
        for day in SETTLEMENT_TEST_DAYS:
            for index in range(SETTLEMENT_PARITY_PROJECT_COUNT):
                project = f"project-{index}"
                direct = connection.execute(
                    "SELECT COUNT(*),SUM(COALESCE(input_cost_floor_nano,0)) FROM calls "
                    "WHERE ts=? AND project=? AND settlement_complete=0", (day, project)).fetchone()
                projected = connection.execute(
                    f"SELECT SUM(n),SUM(floor) FROM {settlement.RECEIPT_SETTLEMENT_TABLE} WHERE day=? AND project=?",
                    (day, project)).fetchone()
                assert (projected[0] or 0) == direct[0]
                assert Decimal(projected[1] or 0) / NANO_USD_PER_USD == Decimal(direct[1] or 0) / NANO_USD_PER_USD
    finally:
        connection.close()


def test_settlement_projection_handles_missing_calls_table():
    connection = sqlite3.connect(":memory:")
    context = SimpleNamespace(db_path=":memory:", _daily_rollup_money_columns={})

    def run_write(operation, *args, **kwargs):
        result = operation()
        connection.commit()
        return result

    with patch.object(ledger_writer_accessors, "resolve_active_ledger_writer_connection", return_value=connection), \
            patch.object(ledger_writer_accessors, "run_wired_ledger_write", side_effect=run_write):
        assert settlement.maintain_receipt_settlement_rollup(
            context, SETTLEMENT_TEST_BOUNDARY, time.monotonic() + SETTLEMENT_TEST_DEADLINE_SECONDS, 1)
        assert settlement.receipt_settlement_rollup_ready(connection, SETTLEMENT_TEST_BOUNDARY)
        assert settlement.read_receipt_settlement_rollup(connection, SETTLEMENT_TEST_DAYS[0], SETTLEMENT_TEST_PROJECT, SETTLEMENT_TEST_BOUNDARY) == {"n": 0, "input_cost_floor": None}
    connection.close()


def test_settlement_receipt_uses_owner_reporting_timezone():
    """The request and maintenance agree even across a UTC date boundary."""
    from spendguard import config
    from spendguard.store import money_ledger
    from spendguard.store.money_ledger import ledger_daily_rollup

    instant = datetime.fromisoformat(SETTLEMENT_TEST_BOUNDARY + "T01:00:00+00:00")
    class FrozenSettlementDateTime:
        @staticmethod
        def now(tz):
            return instant.astimezone(tz)

    clock = SimpleNamespace(datetime=FrozenSettlementDateTime, timezone=timezone)
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE calls (ts TEXT)")
    with patch.object(ledger_daily_rollup, "datetime", clock), \
            patch.object(config, "spend_daily_rollup_reporting_timezone", return_value="America/Los_Angeles"), \
            patch.object(money_ledger, "read_receipt_settlement_rollup", return_value={}) as read:
        with require_ready_receipt_rollups():
            _read_incomplete_settlement_totals(connection, SETTLEMENT_TEST_DAYS[0], SETTLEMENT_TEST_PROJECT)
        assert read.call_args.args[-1] == SETTLEMENT_TEST_DAYS[-1]
    connection.close()


if __name__ == "__main__":
    test_settlement_projection_resumes_and_repairs_calls_only_days()
    test_settlement_projection_matches_each_project_day_at_scale()
    test_settlement_projection_handles_missing_calls_table()
    test_settlement_receipt_uses_owner_reporting_timezone()
