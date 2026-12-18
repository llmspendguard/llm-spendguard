"""A failed ledger query preserves its real error rather than inventing a deadline."""
import contextlib
import hashlib
import pathlib
import sqlite3
import tempfile
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import config, ledger_read
from spendguard.ledger import SpendLedger
from spendguard.store.money_ledger import ledger_write_decorators, ledger_writer
from spendguard.manage.admission import budget_quarantine, budget_unpriced

ERROR_PROOF_EVENT_ID = 17
ERROR_PROOF_BUDGET_S = 0.02
ERROR_PROOF_RECURSIVE_STEPS = 1000000000
ERROR_PROOF_MISSING_TEXT = "no such table"
ERROR_PROOF_TIMEOUT_TEXT = "wall-clock budget"
ERROR_PROOF_EVENTS_TABLE = "spend_events"
ERROR_PROOF_AUDIT_TABLE = "spend_audit"
ERROR_PROOF_DB_NAME = "ledger.sqlite"
ERROR_PROOF_SLOW_SQL = """WITH RECURSIVE work(value) AS
(VALUES(0) UNION ALL SELECT value+1 FROM work WHERE value<?)
SELECT SUM(value) FROM work"""


@contextlib.contextmanager
def isolated_error_proof_ledger(missing_table):
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        path = pathlib.Path(directory) / ERROR_PROOF_DB_NAME
        connection = sqlite3.connect(path, check_same_thread=False)
        SpendLedger(path, owned_connection=connection)
        connection.close()
        ledger = SpendLedger(path)
        with sqlite3.connect(path) as connection:
            connection.execute(f'DROP TABLE "{missing_table}"')
        yield ledger, path


def assert_error_proof_schema_error(operation):
    try:
        operation()
    except Exception as error:
        assert type(error) is ledger_read.LedgerReadSchemaError, f"got {type(error).__name__}: {error}"
        assert ERROR_PROOF_MISSING_TEXT in str(error), str(error)
        assert not isinstance(error, ledger_read.LedgerReadTimeout), f"observed {type(error).__name__}: {error}"
        assert ERROR_PROOF_TIMEOUT_TEXT not in str(error), f"observed {type(error).__name__}: {error}"
    else:
        raise AssertionError("query unexpectedly succeeded")


def get_on_ledger_missing_spend_events_names_the_schema_error():
    with isolated_error_proof_ledger(ERROR_PROOF_EVENTS_TABLE) as (ledger, _):
        assert_error_proof_schema_error(lambda: ledger.get(ERROR_PROOF_EVENT_ID))


def history_missing_audit_names_the_schema_error():
    with isolated_error_proof_ledger(ERROR_PROOF_AUDIT_TABLE) as (ledger, _):
        assert_error_proof_schema_error(lambda: ledger.history(ERROR_PROOF_EVENT_ID))


def spent_dec_missing_events_names_the_schema_error():
    with isolated_error_proof_ledger(ERROR_PROOF_EVENTS_TABLE) as (ledger, _):
        assert_error_proof_schema_error(ledger.spent_dec)


def verify_audit_chain_missing_audit_names_the_schema_error():
    with isolated_error_proof_ledger(ERROR_PROOF_AUDIT_TABLE) as (ledger, _):
        assert_error_proof_schema_error(ledger.verify_audit_chain)


def genuine_query_timeout_still_reports_query_deadline():
    with isolated_error_proof_ledger(ERROR_PROOF_AUDIT_TABLE) as (ledger, _):
        def error_proof_slow_query(reader, *args, **kwargs):
            reader._conn.execute(ERROR_PROOF_SLOW_SQL, (ERROR_PROOF_RECURSIVE_STEPS,)).fetchall()
            raise AssertionError("slow query unexpectedly completed")
        with patch.object(SpendLedger, "_cat_dec", error_proof_slow_query):
            try:
                ledger.spent_dec(deadline_s=ERROR_PROOF_BUDGET_S)
            except ledger_read.LedgerQueryDeadline as error:
                assert isinstance(error.__cause__, ledger_read.LedgerReadTimeout), f"observed {type(error).__name__}: {error}"
            else:
                raise AssertionError("query unexpectedly completed")


def missing_ledger_file_still_reports_open_error():
    with isolated_error_proof_ledger(ERROR_PROOF_AUDIT_TABLE) as (ledger, path):
        ledger.db_path = path.with_suffix(".absent")
        try:
            ledger.get(ERROR_PROOF_EVENT_ID)
        except ledger_read.LedgerReadOpenError:
            pass
        else:
            raise AssertionError("missing ledger unexpectedly opened")


def quarantine_and_reprice_still_refuse_on_schema_error():
    with isolated_error_proof_ledger(ERROR_PROOF_EVENTS_TABLE) as (ledger, path):
        before = hashlib.sha256(path.read_bytes()).digest()
        accessors = budget_quarantine._admission_accessors
        failures = []
        with sqlite3.connect(":memory:") as selector:
            selector.execute("CREATE TABLE spend_events (id INTEGER, cost_basis TEXT)")
            selector.execute("INSERT INTO spend_events VALUES (?, ?)",
                             (ERROR_PROOF_EVENT_ID, budget_unpriced.BASIS_UNPRICED))
            ledger._conn = selector
            with patch.object(accessors, "resolve__ledger", return_value=ledger), \
                 patch.object(ledger_write_decorators, "_resolve_run_ledger_write", return_value=lambda fn: fn()), \
                 patch.object(ledger_writer, "current_ledger_writer_connection", return_value=selector):
                for operation in (lambda: budget_quarantine.quarantine_charge(row=ERROR_PROOF_EVENT_ID),
                                  lambda: budget_unpriced.reprice_unpriced(apply=True)):
                    try:
                        assert_error_proof_schema_error(operation)
                    except AssertionError as error:
                        failures.append(str(error))
        assert hashlib.sha256(path.read_bytes()).digest() == before, "ledger file changed"
        assert not failures, "; ".join(failures)


if __name__ == "__main__":
    cases = (get_on_ledger_missing_spend_events_names_the_schema_error,
             history_missing_audit_names_the_schema_error,
             spent_dec_missing_events_names_the_schema_error,
             verify_audit_chain_missing_audit_names_the_schema_error,
             genuine_query_timeout_still_reports_query_deadline,
             missing_ledger_file_still_reports_open_error,
             quarantine_and_reprice_still_refuse_on_schema_error)
    failed = False
    for case in cases:
        try:
            case()
        except Exception as error:
            failed = True
            print(f"[FAIL] {case.__name__}: {type(error).__name__}: {error}")
        else:
            print(f"[OK] {case.__name__}")
    raise SystemExit(failed)
