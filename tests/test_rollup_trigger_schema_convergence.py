"""A persisted pre-pure-SQL trigger is replaced before the first production write."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-rollup-trigger-schema-convergence-")
import sqlite3
from unittest.mock import patch

from spendguard import config, ledger
from spendguard.store.money_ledger import ledger_daily_rollup


STALE_TRIGGER_NAME = "fixture_stale_rollup_trigger"
STALE_FUNCTION_NAME = "fixture_removed_rollup_function"
EVENT_SOURCE = "rollup-trigger-convergence-fixture"
EVENT_DAY = "fixture-day"
EVENT_AMOUNT = "0.01"


def open_traced_rollup_ledger(database_path, connection, statements):
    initialize_schema = ledger.SpendLedger._initialize_spend_schema

    def trace_admitted_rollup_schema(instance):
        instance._conn.set_trace_callback(statements.append)
        return initialize_schema(instance)

    with patch.object(ledger.SpendLedger, "_initialize_spend_schema", trace_admitted_rollup_schema):
        return ledger.SpendLedger(database_path, owned_connection=connection)


def test_production_open_converges_stale_trigger_and_revision_makes_reopen_cheap(tmp_path):
    database_path = tmp_path / "rollup-trigger-convergence.sqlite"
    initial = ledger.SpendLedger(database_path, owned_connection=config.open_ledger_connection(database_path))
    initial._conn.execute(f"DELETE FROM {ledger_daily_rollup.ROLLUP_TRIGGER_SCHEMA_TABLE}")
    initial._conn.execute(
        f"CREATE TRIGGER {STALE_TRIGGER_NAME} AFTER INSERT ON spend_events "
        f"BEGIN SELECT {STALE_FUNCTION_NAME}(); END")
    initial._conn.commit()
    initial._conn.close()

    raw = sqlite3.connect(database_path)
    try:
        raw.execute("INSERT INTO spend_events(id,source,day) VALUES(?,?,?)",
                    ("raw-defect-witness", EVENT_SOURCE, EVENT_DAY))
    except sqlite3.OperationalError as defect_error:
        assert "no such function" in str(defect_error)
    else:
        raise AssertionError("injected stale trigger did not reproduce the pre-convergence write failure")
    raw.rollback()
    raw.close()

    connection = config.open_ledger_connection(database_path)
    statements = []
    healed = open_traced_rollup_ledger(database_path, connection, statements)
    healed.record_event({"source": EVENT_SOURCE, "day": EVENT_DAY, "realtime_usd": EVENT_AMOUNT})
    assert healed._conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?", (STALE_TRIGGER_NAME,)).fetchone() is None
    assert any("CREATE TRIGGER" in statement.upper() for statement in statements)
    healed._conn.close()

    reopened_connection = config.open_ledger_connection(database_path)
    reopened_statements = []
    reopened = open_traced_rollup_ledger(database_path, reopened_connection, reopened_statements)
    assert not any("CREATE TRIGGER" in statement.upper() or "DROP TRIGGER" in statement.upper()
                   for statement in reopened_statements)
    reopened._conn.close()


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as directory:
        test_production_open_converges_stale_trigger_and_revision_makes_reopen_cheap(Path(directory))
    print("[OK] stale rollup triggers converge once before production writes")
