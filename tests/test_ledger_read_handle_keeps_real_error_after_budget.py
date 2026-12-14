"""Real SQLite failures retain their cause across bounded ledger reads."""
import datetime
import pathlib
import sqlite3
import tempfile
import time
from unittest.mock import patch
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)
from spendguard import budget, config, ledger_read

READ_BUDGET = 0.05
READ_FAST_BUDGET = 5.0
READ_PAUSE = 0.25
READ_RECURSIVE_LIMIT = 1000000000
READ_JUNK = b'deliberately invalid sqlite database for negative control'
READ_MISSING_TABLE_SQL = 'SELECT * FROM table_that_does_not_exist'
READ_MISSING_TEXT = 'no such table: table_that_does_not_exist'
READ_JUNK_TEXT = 'file is not a database'
READ_CLOCK_TEXT = 'wall-clock budget'
READ_SLOW_SQL = 'WITH RECURSIVE work(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM work WHERE x<?) SELECT sum(x) FROM work'
READ_PATH_NAME = 'ledger.sqlite'
READ_AMOUNT = 1.0


def read_handle_fixture(directory):
    path = pathlib.Path(directory) / READ_PATH_NAME
    with sqlite3.connect(path) as connection:
        connection.execute('CREATE TABLE evidence (value INTEGER)')
    return path


def missing_table_after_budget_is_a_schema_error():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        path = read_handle_fixture(directory)
        try:
            with ledger_read._ledger_read_connection(path, time_budget=READ_BUDGET) as connection:
                time.sleep(READ_PAUSE)
                connection.execute(READ_MISSING_TABLE_SQL)
        except Exception as error:
            assert type(error) is ledger_read.LedgerReadSchemaError, f'{type(error).__name__}: {error}'
            assert READ_MISSING_TEXT in str(error) and READ_CLOCK_TEXT not in str(error)
            assert not isinstance(error, ledger_read.LedgerReadTimeout)
        else:
            raise AssertionError('missing table was accepted')


def missing_table_within_budget_is_a_schema_error():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        path = read_handle_fixture(directory)
        try:
            with ledger_read._ledger_read_connection(path, time_budget=READ_FAST_BUDGET) as connection:
                connection.execute(READ_MISSING_TABLE_SQL)
        except Exception as error:
            assert type(error) is ledger_read.LedgerReadSchemaError and READ_MISSING_TEXT in str(error)
        else:
            raise AssertionError('missing table was accepted')


def interrupted_read_still_reports_query_deadline():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        path = read_handle_fixture(directory)
        try:
            with ledger_read._ledger_read_connection(path, time_budget=READ_BUDGET) as connection:
                connection.execute(READ_SLOW_SQL, (READ_RECURSIVE_LIMIT,)).fetchall()
        except ledger_read.LedgerQueryDeadline:
            return
        raise AssertionError('long query was accepted')


def late_successful_read_still_reports_timeout():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        path = read_handle_fixture(directory)
        try:
            with ledger_read._ledger_read_connection(path, time_budget=READ_BUDGET) as connection:
                connection.execute('SELECT 1').fetchone()
                time.sleep(READ_PAUSE)
        except ledger_read.LedgerReadTimeout:
            return
        raise AssertionError('late success was accepted')


def busy_after_budget_still_reports_timeout():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        path = read_handle_fixture(directory)
        with ledger_read._ledger_read_connection(path, time_budget=READ_BUDGET) as connection:
            with sqlite3.connect(path) as writer:
                writer.execute('BEGIN EXCLUSIVE')
                time.sleep(READ_PAUSE)
                try:
                    connection.execute('SELECT * FROM evidence').fetchall()
                except sqlite3.OperationalError as error:
                    assert error.sqlite_errorcode == sqlite3.SQLITE_BUSY
                    raise
                raise AssertionError('exclusive lock did not produce SQLITE_BUSY')


def junk_file_at_open_is_a_corrupt_database_error():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        path = pathlib.Path(directory) / READ_PATH_NAME
        path.write_bytes(READ_JUNK)
        try:
            with ledger_read._ledger_read_connection(path, time_budget=READ_FAST_BUDGET):
                pass
        except Exception as error:
            assert type(error).__name__ == 'LedgerReadCorruptDatabaseError', f'{type(error).__name__}: {error}'
            assert isinstance(error, ledger_read.LedgerReadOpenError)
            assert not isinstance(error, ledger_read.LedgerReadTimeout)
            assert READ_JUNK_TEXT in str(error) and READ_CLOCK_TEXT not in str(error)
        else:
            raise AssertionError('junk database was accepted')


def missing_file_at_open_is_a_plain_open_error():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        try:
            with ledger_read._ledger_read_connection(pathlib.Path(directory) / READ_PATH_NAME, time_budget=READ_FAST_BUDGET):
                pass
        except Exception as error:
            assert type(error) is ledger_read.LedgerReadOpenError, f'{type(error).__name__}: {error}'
        else:
            raise AssertionError('missing database was accepted')


def budget_read_of_junk_file_still_refuses():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        path = pathlib.Path(directory) / READ_PATH_NAME
        path.write_bytes(READ_JUNK)
        with patch.object(config, 'db_path', return_value=path):
            try:
                budget.spent_since(datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d'), deadline_s=READ_FAST_BUDGET)
            except Exception as error:
                print(f'budget read: {type(error).__name__}: {error}', flush=True)
                assert type(error).__name__ == 'LedgerReadCorruptDatabaseError', f'{type(error).__name__}: {error}'
                assert isinstance(error, ledger_read.LedgerReadOpenError) and not isinstance(error, ledger_read.LedgerReadTimeout)
            else:
                raise AssertionError('budget read admitted junk')


def budget_cap_check_of_junk_file_still_refuses():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        path = pathlib.Path(directory) / READ_PATH_NAME
        path.write_bytes(READ_JUNK)
        with patch.object(config, 'db_path', return_value=path):
            try:
                budget.exceeded(pending=READ_AMOUNT, deadline_s=READ_FAST_BUDGET)
            except ledger_read.LedgerReadError:
                return
            raise AssertionError('budget cap check admitted junk')


if __name__ == '__main__':
    failures = []
    cases = (missing_table_after_budget_is_a_schema_error, missing_table_within_budget_is_a_schema_error,
             interrupted_read_still_reports_query_deadline, late_successful_read_still_reports_timeout,
             busy_after_budget_still_reports_timeout, junk_file_at_open_is_a_corrupt_database_error,
             missing_file_at_open_is_a_plain_open_error, budget_read_of_junk_file_still_refuses,
             budget_cap_check_of_junk_file_still_refuses)
    for case in cases:
        try:
            case()
        except Exception as error:
            if case is busy_after_budget_still_reports_timeout and isinstance(error, ledger_read.LedgerReadTimeout):
                print(f'[OK] {case.__name__}', flush=True)
                continue
            failures.append(case.__name__)
            print(f'[FAIL] {case.__name__}: {type(error).__name__}: {error}', flush=True)
        else:
            print(f'[OK] {case.__name__}', flush=True)
    raise SystemExit(bool(failures))
