"""Reconcile source reads use the existing day index on a realistic ledger."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reconcile-month-index-")

from contextlib import contextmanager
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from spendguard import budget, config, ledger_read, reconcile_estimate_stage
from spendguard.analyze.reconciliation import reconcile_gap_ownership
from spendguard.ledger import SpendLedger, _DecSum

MONTH_INDEX_FIXTURE_MONTHS = 12
MONTH_INDEX_FIXTURE_ROWS_PER_MONTH = 18000
MONTH_INDEX_FIXTURE_YEAR = 2026
MONTH_INDEX_FIXTURE_LAST_MONTH = 12
MONTH_INDEX_FIXTURE_DAY = 1
MONTH_INDEX_FIXTURE_BUDGET_S = config.LEDGER_READ_TIME_BUDGET_S
MONTH_INDEX_FIXTURE_DATABASE = "month-index.db"
MONTH_INDEX_FIXTURE_PROVIDER = "fixture-provider"
MONTH_INDEX_FIXTURE_PROJECT = "fixture-project"
MONTH_INDEX_FIXTURE_MODEL = "fixture-model"
MONTH_INDEX_FIXTURE_AMOUNT = "1"
MONTH_INDEX_FIXTURE_BATCH = "batch"
MONTH_INDEX_FIXTURE_MARKER = "fixture-marker"
MONTH_INDEX_FIXTURE_MARKER_PERIOD = 100


def run_reconcile_month_indexed_reads():
    """Check real statements and elapsed time, including estimate staging."""
    with tempfile.TemporaryDirectory(prefix="sg-month-index-fixture-") as directory:
        path = Path(directory) / MONTH_INDEX_FIXTURE_DATABASE
        ledger = SpendLedger(db_path=path, owned_connection=config.open_ledger_connection(path))
        connection = ledger._conn
        connection.executemany(
            "INSERT INTO spend_events(id,day,provider,project_primary,model,batch_usd,cost_type,reconciled,recon_marker) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ((f"{month}-{row}", f"{MONTH_INDEX_FIXTURE_YEAR:04d}-{month:02d}-{MONTH_INDEX_FIXTURE_DAY:02d}",
              MONTH_INDEX_FIXTURE_PROVIDER, MONTH_INDEX_FIXTURE_PROJECT, MONTH_INDEX_FIXTURE_MODEL,
              MONTH_INDEX_FIXTURE_AMOUNT, MONTH_INDEX_FIXTURE_BATCH, 0,
              budget._RECONCILED if row % MONTH_INDEX_FIXTURE_MARKER_PERIOD == 0 else MONTH_INDEX_FIXTURE_MARKER)
             for month in range(1, MONTH_INDEX_FIXTURE_MONTHS + 1)
             for row in range(MONTH_INDEX_FIXTURE_ROWS_PER_MONTH)))
        connection.commit()
        day_indexes = {row[1] for row in connection.execute("PRAGMA index_list(spend_events)")
                       if [column[2] for column in connection.execute(f'PRAGMA index_info("{row[1]}")')] == ["day"]}
        assert day_indexes, "schema must have a single-column day index"
        since = f"{MONTH_INDEX_FIXTURE_YEAR:04d}-{MONTH_INDEX_FIXTURE_LAST_MONTH:02d}-{MONTH_INDEX_FIXTURE_DAY:02d}"
        month_rows = connection.execute("SELECT COUNT(*) FROM spend_events WHERE day>=?", (since,)).fetchone()[0]
        assert month_rows == MONTH_INDEX_FIXTURE_ROWS_PER_MONTH
        original_owner = ledger_read._ledger_read_connection
        statements = []

        @contextmanager
        def capture_reconcile_month_source(*args, **kwargs):
            with original_owner(*args, **kwargs) as source:
                source.set_trace_callback(statements.append)
                yield source

        elapsed = {}
        with patch.object(reconcile_estimate_stage, "_ledger_read_connection", capture_reconcile_month_source), \
             patch.object(reconcile_gap_ownership, "_ledger_read_connection", capture_reconcile_month_source):
            started = time.monotonic()
            reconcile_gap_ownership.apply_reconcile_gap_provider_ownership(ledger, since)
            elapsed["ownership"] = time.monotonic() - started
            started = time.monotonic()
            with reconcile_estimate_stage.stage_reconcile_estimate_cells(
                    since, budget._TRUE_DOWN_CONV, str, path=path) as (stage, gaps):
                assert not gaps
                assert stage.execute("SELECT COUNT(*) FROM cells").fetchone()[0] == month_rows
            elapsed["estimate"] = time.monotonic() - started
            started = time.monotonic()
            assert list(reconcile_estimate_stage.iter_reconcile_gate_project_days(since, path=path))
            elapsed["project-days"] = time.monotonic() - started
        selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT ")
                   and "FROM spend_events" in sql]
        assert len(selects) == 3, selects
        connection.create_aggregate("dec_sum", 1, _DecSum)
        plan_failures = []
        for name, sql in zip(elapsed, selects):
            plan = [row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + sql)]
            print(f"{name}: month_rows={month_rows} elapsed={elapsed[name]:.6f}s plan={plan}")
            assert elapsed[name] < MONTH_INDEX_FIXTURE_BUDGET_S, (name, elapsed[name])
            if not any("SEARCH spend_events USING INDEX " + index + " (day>" in line
                       for line in plan for index in day_indexes):
                plan_failures.append((name, plan, day_indexes))
            if any("SCAN spend_events" in line for line in plan):
                plan_failures.append((name, plan))
        connection.close()
        assert not plan_failures, plan_failures


if __name__ == "__main__":
    run_reconcile_month_indexed_reads()
