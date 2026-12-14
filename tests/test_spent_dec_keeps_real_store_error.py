"""Preserve SQLite store failures while retaining genuine aggregate deadlines."""
import inspect
import pathlib
import sqlite3
import tempfile
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import config, ledger_read
from spendguard.ledger import SpendLedger

STORE_ERROR_DB_NAME = "ledger.sqlite"
STORE_ERROR_DIRECTORY_NAME = "directory-as-database"
STORE_ERROR_JUNK_NAME = "junk.sqlite"
STORE_ERROR_JUNK_CONTENT = b"this is not a sqlite database"
STORE_ERROR_OPEN_TEXT = "unable to open database file"
STORE_ERROR_JUNK_TEXT = "file is not a database"
STORE_ERROR_MISSING_TEXT = "no such table: spend_events"
STORE_ERROR_TIMEOUT_TEXT = "wall-clock budget"
STORE_ERROR_DROP_SQL = "DROP TABLE spend_events"
STORE_ERROR_SLOW_SQL = "WITH RECURSIVE work(value) AS (VALUES(0) UNION ALL SELECT value+1 FROM work WHERE value<?) SELECT SUM(value) FROM work"
STORE_ERROR_RECURSIVE_STEPS = 1000000000
STORE_ERROR_TINY_DEADLINE_S = 1e-9
STORE_ERROR_SCAN_DEADLINE_S = 0.01


def make_store_error_ledger(directory):
    path = pathlib.Path(directory) / STORE_ERROR_DB_NAME
    connection = sqlite3.connect(path, check_same_thread=False)
    ledger = SpendLedger(path, owned_connection=connection)
    connection.commit()
    return ledger


def assert_store_entry_error(ledger, expected_text):
    try:
        inspect.unwrap(SpendLedger.spent_dec)(ledger, deadline_s=None)
    except Exception as error:
        assert isinstance(error, sqlite3.DatabaseError), f"{type(error).__name__}: {error}"
        assert not isinstance(error, ledger_read.LedgerReadTimeout), f"{type(error).__name__}: {error}"
        assert expected_text in str(error), str(error)
        assert STORE_ERROR_TIMEOUT_TEXT not in str(error), str(error)
    else:
        raise AssertionError("ledger unexpectedly opened")


def unopenable_ledger_on_entry_reports_the_open_error():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        ledger = make_store_error_ledger(directory)
        ledger._conn.close()
        ledger._conn = None
        ledger.db_path = pathlib.Path(directory) / STORE_ERROR_DIRECTORY_NAME
        ledger.db_path.mkdir()
        assert_store_entry_error(ledger, STORE_ERROR_OPEN_TEXT)


def not_a_database_on_entry_reports_the_real_error():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        ledger = make_store_error_ledger(directory)
        ledger._conn.close()
        ledger._conn = None
        ledger.db_path = pathlib.Path(directory) / STORE_ERROR_JUNK_NAME
        ledger.db_path.write_bytes(STORE_ERROR_JUNK_CONTENT)
        assert_store_entry_error(ledger, STORE_ERROR_JUNK_TEXT)


def missing_table_with_passed_clock_is_not_a_deadline():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        ledger = make_store_error_ledger(directory)
        connection = ledger._conn
        try:
            connection.execute(STORE_ERROR_DROP_SQL)
            connection.commit()
            try:
                inspect.unwrap(SpendLedger.spent_dec)(ledger, deadline_s=STORE_ERROR_TINY_DEADLINE_S)
            except Exception as error:
                assert type(error) is sqlite3.OperationalError, f"{type(error).__name__}: {error}"
                assert STORE_ERROR_MISSING_TEXT in str(error), str(error)
                assert ledger._conn is connection, "connection was replaced"
            else:
                raise AssertionError("missing table unexpectedly queried")
        finally:
            if ledger._conn is not None:
                ledger._conn.close()


def genuine_expiry_still_reports_query_deadline():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        ledger = make_store_error_ledger(directory)
        def slow_store_error_aggregate(current, *args, **kwargs):
            current._conn.execute(STORE_ERROR_SLOW_SQL, (STORE_ERROR_RECURSIVE_STEPS,)).fetchall()
        try:
            with patch.object(SpendLedger, "_cat_dec", slow_store_error_aggregate):
                try:
                    inspect.unwrap(SpendLedger.spent_dec)(ledger, deadline_s=STORE_ERROR_SCAN_DEADLINE_S)
                except ledger_read.LedgerQueryDeadline:
                    assert ledger._conn.execute("SELECT 1").fetchone()[0] == 1, "assertion failed: ledger._conn.execute('SELECT 1').fetchone()[0] == 1"
                else:
                    raise AssertionError("slow query unexpectedly completed")
        finally:
            if ledger._conn is not None:
                ledger._conn.close()


def assert_expired_reconnect_store_error(ledger, expected_class, expected_text):
    def slow_reconnect_error_aggregate(current, *args, **kwargs):
        current._conn.execute(STORE_ERROR_SLOW_SQL, (STORE_ERROR_RECURSIVE_STEPS,)).fetchall()

    try:
        with patch.object(SpendLedger, "_cat_dec", slow_reconnect_error_aggregate):
            inspect.unwrap(SpendLedger.spent_dec)(ledger, deadline_s=STORE_ERROR_SCAN_DEADLINE_S)
    except Exception as error:
        observed = f"{type(error).__name__}: {error}"
        assert type(error) is expected_class, observed
        assert not isinstance(error, (ledger_read.LedgerQueryDeadline, ledger_read.LedgerReadTimeout)), observed
        assert expected_text in str(error), observed
        assert STORE_ERROR_TIMEOUT_TEXT not in str(error), observed
        context = error.__context__
        while context is not None and not isinstance(context, ledger_read.LedgerQueryDeadline):
            context = context.__context__
        assert context is not None, observed
        return observed
    finally:
        if ledger._conn is not None:
            ledger._conn.close()
    raise AssertionError("slow query unexpectedly completed")


def failed_reconnect_after_expiry_reports_the_real_open_error():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        ledger = make_store_error_ledger(directory)
        ledger.db_path = pathlib.Path(directory) / STORE_ERROR_DIRECTORY_NAME
        ledger.db_path.mkdir()
        return assert_expired_reconnect_store_error(ledger, sqlite3.OperationalError, STORE_ERROR_OPEN_TEXT)


def failed_reconnect_to_a_junk_file_after_expiry_reports_the_real_error():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        ledger = make_store_error_ledger(directory)
        ledger.db_path = pathlib.Path(directory) / STORE_ERROR_JUNK_NAME
        ledger.db_path.write_bytes(STORE_ERROR_JUNK_CONTENT)
        return assert_expired_reconnect_store_error(ledger, sqlite3.DatabaseError, STORE_ERROR_JUNK_TEXT)


def decorated_read_of_unopenable_ledger_still_refuses():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        ledger = make_store_error_ledger(directory)
        ledger._conn.close()
        ledger._conn = None
        ledger.db_path = pathlib.Path(directory) / STORE_ERROR_DIRECTORY_NAME
        ledger.db_path.mkdir()
        try:
            ledger.spent_dec()
        except Exception as error:
            return f"{type(error).__name__}: {error}"
        raise AssertionError("public read unexpectedly succeeded")


if __name__ == "__main__":
    failures = 0
    for case in (unopenable_ledger_on_entry_reports_the_open_error,
                 not_a_database_on_entry_reports_the_real_error,
                 missing_table_with_passed_clock_is_not_a_deadline,
                 genuine_expiry_still_reports_query_deadline,
                 failed_reconnect_after_expiry_reports_the_real_open_error,
                 failed_reconnect_to_a_junk_file_after_expiry_reports_the_real_error,
                 decorated_read_of_unopenable_ledger_still_refuses):
        try:
            detail = case()
            print(f"[OK] {case.__name__}" + (f": {detail}" if detail else ""))
        except Exception as error:
            failures += 1
            print(f"[FAIL] {case.__name__}: {type(error).__name__}: {error}")
    raise SystemExit(bool(failures))
