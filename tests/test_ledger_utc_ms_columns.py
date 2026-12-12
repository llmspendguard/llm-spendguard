"""Generated UTC millisecond columns and absolute-time binding regression checks."""
import datetime
import functools
import operator
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard.store.call_corpus import calls, callio, routing_audit
from spendguard.store.configuration import ledger_connection
from spendguard.store.money_ledger.ledger import SpendLedger
from spendguard.analyze.cost_estimation import calibrate
from spendguard.store.spend_search import ledger_read

UTC_MS_TABLES = {
    'calls': ('ts', 'ts_utc_ms', 'idx_calls_ts_utc_ms'),
    'decisions': ('ts', 'ts_utc_ms', 'idx_decisions_ts_utc_ms'),
    'call_io': ('ts', 'ts_utc_ms', 'idx_call_io_ts_utc_ms'),
    'cost_predictions': ('ts', 'ts_utc_ms', 'idx_cost_predictions_ts_utc_ms'),
    'spend_events': ('occurred_at', 'occurred_at_utc_ms', 'idx_spend_events_occurred_at_utc_ms'),
}
UTC_MS_ROWS = ('2023-12-31T20:00:00+00:00', '2023-12-31T23:59:59+00:00',
               '2024-01-01T00:00:00+00:00', '2024-01-01T00:00:01+00:00',
               '2024-01-01T06:00:00+00:00', '2024-01-01T12:00:00+00:00',
               '2024-01-02T00:00:00+00:00', '2024-01-01T06:00:00',
               '2024-01-01T06:00:00.250Z', '2024-01-01')
UTC_MS_COMPARISONS = {'>=': operator.ge, '>': operator.gt, '<=': operator.le, '<': operator.lt}
UTC_MS_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
UTC_MS_SPELLINGS = ('2024-01-01T00:00:00+00:00', '2024-01-01T00:00:00Z',
                    '2024-01-01T00:00:00.123Z', '2024-01-01T00:00:00.123456+00:00',
                    '2024-01-01T00:00:00.0005Z', '2024-01-01T05:30:00+05:30',
                    '2023-12-31T19:00:00-05:00', '2024-01-01 00:00:00',
                    '2024-01-01', '2024-01-01T00:00:00',
                    '1969-12-31T23:59:59.500+00:00')
UTC_MS_INVALID = ('2024-01-01t00:00:00', 'not-a-time', '')
UTC_MS_MICROSECONDS_PER_MILLISECOND = 1000
UTC_MS_SECONDS_PER_DAY = 86400


def utc_ms_test_instant(value):
    if isinstance(value, (int, float)):
        return datetime.datetime.fromtimestamp(value, datetime.timezone.utc)
    if isinstance(value, str):
        value = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc)


def check_utc_ms_schema_and_upgrade():
    for table, (source, column, index) in UTC_MS_TABLES.items():
        connection = sqlite3.connect(':memory:')
        if table == 'spend_events':
            ledger = SpendLedger(':memory:', owned_connection=connection)
            initialize = ledger._initialize_spend_schema
        else:
            initializers = {'calls': calls._ensure_call_observation_schema,
                            'decisions': routing_audit.ensure_decisions_call_fk_schema,
                            'call_io': callio._ensure_callio_schema,
                            'cost_predictions': calibrate._ensure_cost_predictions_schema}
            initialize = functools.partial(initializers[table], connection)
        initialize()
        before = connection.execute('PRAGMA schema_version').fetchone()
        initialize()
        assert connection.execute('PRAGMA schema_version').fetchone() == before, table
        visible = {row[1] for row in connection.execute(f'PRAGMA table_info({table})')}
        extended = {row[1]: row[6] for row in connection.execute(f'PRAGMA table_xinfo({table})')}
        assert column not in visible and extended.get(column) in (2, 3), table
        assert index in {row[1] for row in connection.execute(f'PRAGMA index_list({table})')}, table
        plan = connection.execute(f'EXPLAIN QUERY PLAN SELECT {source} FROM {table} WHERE {column} >= ?', (0,))
        assert any(index in row[3] for row in plan), table
        # Recreate the pre-upgrade state from the real schema, retaining all
        # its ordinary columns and constraints while removing the new column.
        connection.execute(f'DROP INDEX {index}')
        connection.execute(f'ALTER TABLE {table} DROP COLUMN {column}')
        for timestamp in (*UTC_MS_SPELLINGS, *UTC_MS_INVALID):
            connection.execute(f'INSERT INTO {table} ({source}) VALUES (?)', (timestamp,))
        original = [tuple(row) for row in connection.execute(f'SELECT rowid,{source} FROM {table} ORDER BY rowid')]
        initialize()
        upgraded = [tuple(row) for row in connection.execute(f'SELECT rowid,{source},{column} FROM {table} ORDER BY rowid')]
        assert [(row[0], row[1]) for row in upgraded] == original, table
        for _, timestamp, actual in upgraded:
            if timestamp in UTC_MS_INVALID:
                assert actual is None, (table, timestamp, actual)
            else:
                delta = utc_ms_test_instant(timestamp) - UTC_MS_EPOCH
                microseconds = ((delta.days * UTC_MS_SECONDS_PER_DAY + delta.seconds)
                                * UTC_MS_MICROSECONDS_PER_MILLISECOND ** 2 + delta.microseconds)
                expected = (microseconds + UTC_MS_MICROSECONDS_PER_MILLISECOND // 2) // UTC_MS_MICROSECONDS_PER_MILLISECOND
                assert actual == expected, (table, timestamp, actual, expected)
        assert index in {row[1] for row in connection.execute(f'PRAGMA index_list({table})')}, table
        connection.close()


def check_utc_ms_binder_sql():
    connection = sqlite3.connect(':memory:')
    calls._ensure_call_observation_schema(connection)
    for number, row in enumerate(UTC_MS_ROWS):
        connection.execute('INSERT INTO calls (id, ts) VALUES (?, ?)', (str(number), row))
    at = datetime.datetime(2024, 1, 1, 6, tzinfo=datetime.timezone.utc)
    bounds = ('2024-01-01T06:00:00+00:00', '2024-01-01T06:00:00Z',
              '2024-01-01T11:00:00+05:00', '2024-01-01T01:00:00-05:00',
              '2024-01-01T06:00:00.5+00:00', '2024-01-01T06:00:00.0004+00:00',
              '2024-01-01 06:00:00', '2024-01-01', '2024-01-01T06:00:00',
              at.timestamp() + .5, int(at.timestamp()), at)
    for bound in bounds:
        for comparison, compare in UTC_MS_COMPARISONS.items():
            normalized = ledger_read.normalize_ledger_time_bound(bound, 'bound', comparison)
            parameter = ledger_read.bind_ledger_time_bound(normalized, precision='utc_ms')
            actual = {row[0] for row in connection.execute(
                f'SELECT ts FROM calls WHERE ts_utc_ms {comparison} ?', (parameter,))}
            expected = {row for row in UTC_MS_ROWS if compare(utc_ms_test_instant(row), utc_ms_test_instant(bound))}
            assert actual == expected, ('Z < / offset / space separator / date-only >', bound, comparison, actual, expected)
    connection.close()


def check_utc_ms_refusals():
    for value, comparison in (('', '>='), ('2024-01-01', '=')):
        normalized = ledger_read.normalize_ledger_time_bound(value, 'bound', comparison)
        try:
            ledger_read.bind_ledger_time_bound(normalized, precision='utc_ms')
        except ValueError:
            pass
        else:
            raise AssertionError((value, comparison))
    day_bound = ledger_read.normalize_ledger_time_bound('2024-01-01', 'bound', precision='day')
    try:
        ledger_read.bind_ledger_time_bound(day_bound, precision='utc_ms')
    except ValueError as exc:
        assert 'calendar-day bound has no instant' in str(exc)
    else:
        raise AssertionError('calendar-day bound accepted as an instant')
    for value in ('2024-01-01', '2024-01-01T06:00:00Z', '2024-01-01 06:00:00'):
        assert ledger_read.bind_ledger_time_bound(ledger_read.normalize_ledger_time_bound(value, 'bound')) == value


def check_utc_ms_sqlite_floor():
    with patch.object(sqlite3, 'sqlite_version_info', (3, 30, 1)), \
         patch.object(ledger_connection, '_cfg_get', side_effect=AssertionError('SQL path reached')):
        try:
            ledger_connection.open_ledger_connection(':memory:')
        except ledger_connection.LedgerSQLiteVersionError:
            pass
        else:
            raise AssertionError('SQLite floor not enforced')
    with tempfile.TemporaryDirectory() as directory, patch.object(sqlite3, 'sqlite_version_info', (3, 31, 0)):
        connection = ledger_connection.open_ledger_connection(Path(directory) / 'floor.sqlite')
        connection.close()


if __name__ == '__main__':
    check_utc_ms_schema_and_upgrade()
    check_utc_ms_binder_sql()
    check_utc_ms_refusals()
    check_utc_ms_sqlite_floor()
    print('ledger UTC millisecond column regressions passed')
