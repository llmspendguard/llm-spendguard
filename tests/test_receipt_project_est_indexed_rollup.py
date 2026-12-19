"""Receipt project estimates remain scoped, indexed and migration-safe."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)
import pathlib
import time
from datetime import date, timedelta

import spendguard
from spendguard.store.money_ledger import maintain_closed_day_rollups
from spendguard.store.money_ledger import ledger_daily_rollup, ledger_receipt_est_rollup
from spendguard.store.reference_data import NANO_USD_PER_USD
from test_ledger_daily_rollup import (
    daily_guard_fixture, daily_guard_verified_cache, DAILY_GUARD_CLOSED_DAYS,
    DAILY_GUARD_HOT_READ_BOUND_SECONDS,
)


PROJECT_EST_TEST_PROJECT = "project-est-scope"
PROJECT_EST_OTHER_PROJECT = "project-est-other"
PROJECT_EST_AMOUNT_NANOS = 125000000
PROJECT_EST_TEST_ROWS = 24
PROJECT_EST_OWNER_TICKS = 30
PROJECT_EST_CORRECTED_NANOS = 7


def test_project_est_indexed_rollup_selection_and_pending():
    with daily_guard_fixture(PROJECT_EST_TEST_ROWS) as (writer, days):
        closed_day = days[-1]
        for index, (event_id,) in enumerate(writer._conn.execute("SELECT id FROM spend_events").fetchall()):
            team = PROJECT_EST_TEST_PROJECT if index % 4 in (0, 2) else PROJECT_EST_OTHER_PROJECT
            project = PROJECT_EST_TEST_PROJECT if index % 4 in (1, 2) else PROJECT_EST_OTHER_PROJECT
            writer._conn.execute(
                "UPDATE spend_events SET day=?,team=?,project_primary=?,est_chat_usd=?,est_chat_usd_nano=?,"
                "billed=0,is_meta=0,status='posted' WHERE id=?",
                (closed_day, team, project, str(PROJECT_EST_AMOUNT_NANOS / NANO_USD_PER_USD),
                 PROJECT_EST_AMOUNT_NANOS, event_id))
        writer._conn.commit()
        boundary = ledger_daily_rollup.reporting_rollup_open_day(
            writer._daily_rollup_settings.spend_daily_rollup_reporting_timezone())

        def selected():
            with ledger_receipt_est_rollup.require_ready_receipt_rollups():
                return ledger_receipt_est_rollup.read_receipt_est_rollup(
                    writer, closed_day, closed_day, boundary, lambda _: None, selected_project=PROJECT_EST_TEST_PROJECT)

        try:
            selected()
        except ledger_receipt_est_rollup.ReceiptRollupNotReady as error:
            assert closed_day in str(error)
        else:
            raise AssertionError("unbuilt project estimate projection did not defer with its frontier")

        for _ in range(PROJECT_EST_OWNER_TICKS):
            progress = maintain_closed_day_rollups(
                writer.db_path, deadline_at=time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS)
            if progress.get("receipt_backfill_complete"):
                break
        else:
            raise AssertionError(f"owner did not finish receipt backfill: {progress}")

        all_rows = ledger_receipt_est_rollup.read_receipt_est_rollup(
            writer, closed_day, closed_day, boundary, lambda _: None)
        expected = [tuple(row) for row in all_rows if PROJECT_EST_TEST_PROJECT in (row[3], row[4])]
        queries = []
        writer._conn.set_trace_callback(queries.append)
        try:
            actual = selected()
        finally:
            writer._conn.set_trace_callback(None)
        assert sorted(map(tuple, actual), key=repr) == sorted(expected, key=repr)
        assert sum(row[-1] for row in actual) == PROJECT_EST_TEST_ROWS * 3 / 4 * PROJECT_EST_AMOUNT_NANOS / NANO_USD_PER_USD
        raw_reads = [query for query in queries if "from spend_events" in query.lower()]
        assert all(f"day>='{boundary}'" in query for query in raw_reads), queries
        indexed_reads = [query for query in queries if "select" in query.lower()
                         and PROJECT_EST_TEST_PROJECT in query and "from spend_events" not in query.lower()]
        assert indexed_reads, queries
        plans = [tuple(row) for query in indexed_reads for row in writer._conn.execute("EXPLAIN QUERY PLAN " + query)]
        assert any("INDEX" in str(row[-1]).upper() and "PROJECT" in str(row[-1]).upper()
                   for row in plans), plans


def test_project_est_backfill_resumes_and_repairs_corrections():
    from spendguard.store.money_ledger import ledger_project_est_rollup

    with daily_guard_fixture(PROJECT_EST_TEST_ROWS) as (writer, days):
        writer._conn.execute(
            "UPDATE spend_events SET team=?, project_primary=?, est_chat_usd_nano=?, est_chat_usd=?, "
            "billed=0, is_meta=0, status='posted'",
            (PROJECT_EST_TEST_PROJECT, PROJECT_EST_TEST_PROJECT, PROJECT_EST_AMOUNT_NANOS,
             str(PROJECT_EST_AMOUNT_NANOS / NANO_USD_PER_USD)))
        writer._conn.commit()
        daily_guard_verified_cache(writer, None)
        context = ledger_daily_rollup._ROLLUP_AUDIT_CONTEXTS[str(pathlib.Path(writer.db_path).resolve())]
        boundary = ledger_daily_rollup.reporting_rollup_open_day(
            writer._daily_rollup_settings.spend_daily_rollup_reporting_timezone())

        def maintain():
            return ledger_project_est_rollup.maintain_project_est_rollup(
                context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, 1)

        assert not maintain()
        cursor = writer._conn.execute(
            f"SELECT cursor FROM {ledger_project_est_rollup.PROJECT_EST_STATE_TABLE}").fetchone()[0]
        assert cursor is not None
        ticks = 1
        while not maintain():
            ticks += 1
            assert ticks < PROJECT_EST_OWNER_TICKS
        assert ticks >= DAILY_GUARD_CLOSED_DAYS
        before = ledger_daily_rollup.read_closed_day_change_counter(writer._conn)
        writer._conn.execute("UPDATE spend_events SET est_chat_usd_nano=? WHERE day=?",
                             (PROJECT_EST_CORRECTED_NANOS, days[-1]))
        writer._conn.commit()
        assert ledger_daily_rollup.read_closed_day_change_counter(writer._conn) > before
        ticks = 0
        while not maintain():
            ticks += 1
            assert ticks < PROJECT_EST_OWNER_TICKS
        actual = writer._conn.execute(
            f"SELECT SUM(est_nano) FROM {ledger_project_est_rollup.PROJECT_EST_ROLLUP_TABLE} WHERE day=?",
            (days[-1],)).fetchone()[0]
        expected = writer._conn.execute(
            "SELECT SUM(est_chat_usd_nano) FROM spend_events WHERE day=?", (days[-1],)).fetchone()[0]
        assert actual == expected


def test_project_est_open_day_uses_bounded_index_range():
    from spendguard.store.money_ledger import ledger_project_est_rollup

    with daily_guard_fixture(PROJECT_EST_TEST_ROWS) as (writer, days):
        for _ in range(PROJECT_EST_OWNER_TICKS):
            progress = maintain_closed_day_rollups(
                writer.db_path, deadline_at=time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS)
            if progress.get("receipt_backfill_complete"):
                break
        else:
            raise AssertionError(f"owner did not finish receipt backfill: {progress}")
        queries = []
        writer._conn.set_trace_callback(queries.append)
        try:
            ledger_project_est_rollup.read_project_est_rollup(writer._conn, days[0], days[0], days[0])
        finally:
            writer._conn.set_trace_callback(None)
        tomorrow = (date.fromisoformat(days[0]) + timedelta(days=1)).isoformat()
        reads = [query for query in queries if "from spend_events" in query.lower()]
        assert reads and all(days[0] in query and tomorrow in query for query in reads), queries
        plans = [tuple(row) for query in reads for row in writer._conn.execute("EXPLAIN QUERY PLAN " + query)]
        event_plans = [row for row in plans if "spend_events" in str(row[-1]).lower()]
        assert event_plans, plans
        assert all("SEARCH" in str(row[-1]).upper() and "INDEX" in str(row[-1]).upper()
                   for row in event_plans), plans


if __name__ == "__main__":
    spendguard.require()
    test_project_est_indexed_rollup_selection_and_pending()
    test_project_est_backfill_resumes_and_repairs_corrections()
    test_project_est_open_day_uses_bounded_index_range()
    print("[OK] project estimate rollup selection, index and pending")
