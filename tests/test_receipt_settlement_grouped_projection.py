"""Grouped settlement projection is identical to the existing project reader."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)

import sqlite3
from spendguard.store.money_ledger import ledger_receipt_settlement_rollup as settlement

BOUNDARY = '2020-01-04'
SINCE = '2020-01-01'
PROJECTS = ('alpha', 'beta', 'missing')


def grouped_settlement_fixture(floor):
    connection = sqlite3.connect(':memory:')
    connection.execute(f'CREATE TABLE calls (ts TEXT, project TEXT, settlement_complete INTEGER, {floor} INTEGER)')
    connection.executemany('INSERT INTO calls VALUES (?,?,?,?)', [
        ('2020-01-01', 'alpha', 0, 1), ('2020-01-02', 'beta', 0, None),
        ('2020-01-04T03:00:00', 'alpha', 0, 3), ('2020-01-04T04:00:00', 'beta', 1, 9),
        (None, 'alpha', 0, 8), ('2020-01-04', None, 0, 10)])
    connection.execute(f'CREATE TABLE {settlement.RECEIPT_SETTLEMENT_TABLE} (day TEXT, project TEXT, n INTEGER, floor)')
    connection.executemany(f'INSERT INTO {settlement.RECEIPT_SETTLEMENT_TABLE} VALUES (?,?,?,?)', [
        ('2020-01-01', 'alpha', 1, 1), ('2020-01-02', 'beta', 1, 0 if floor.endswith('_nano') else None)])
    connection.execute(f'CREATE TABLE {settlement.RECEIPT_SETTLEMENT_STATE_TABLE} (singleton INTEGER, frontier TEXT)')
    connection.execute(f'INSERT INTO {settlement.RECEIPT_SETTLEMENT_STATE_TABLE} VALUES (1,?)', (BOUNDARY,))
    connection.execute(f'CREATE TABLE {settlement.RECEIPT_SETTLEMENT_DIRTY_TABLE} (day TEXT)')
    connection.execute(f'CREATE TABLE {settlement.RECEIPT_SETTLEMENT_SCHEMA_TABLE} (singleton INTEGER, floor_column TEXT)')
    connection.execute(f'INSERT INTO {settlement.RECEIPT_SETTLEMENT_SCHEMA_TABLE} VALUES (1,?)', (floor,))
    return connection


def test_grouped_settlement_matches_project_reads():
    for floor in ('input_cost_floor_nano', 'input_cost_floor'):
        connection = grouped_settlement_fixture(floor)
        for since in (SINCE, BOUNDARY, BOUNDARY + 'T02:00:00'):
            expected = {project: settlement.read_receipt_settlement_rollup(connection, since, project, BOUNDARY)
                        for project in PROJECTS}
            actual = settlement.read_receipt_settlement_rollup_by_project(connection, since, BOUNDARY)
            assert None not in actual
            assert {project: actual.get(project, {'n': 0, 'input_cost_floor': None}) for project in PROJECTS} == expected
        connection.close()


def test_grouped_settlement_respects_readiness_and_missing_schema():
    connection = grouped_settlement_fixture('input_cost_floor_nano')
    connection.execute(f'INSERT INTO {settlement.RECEIPT_SETTLEMENT_DIRTY_TABLE} VALUES (?)', (SINCE,))
    for reader in (lambda: settlement.read_receipt_settlement_rollup(connection, SINCE, 'alpha', BOUNDARY),
                   lambda: settlement.read_receipt_settlement_rollup_by_project(connection, SINCE, BOUNDARY)):
        try:
            reader()
        except settlement.ReceiptRollupNotReady:
            pass
        else:
            raise AssertionError('dirty projection was accepted')
    connection.close()
    missing = sqlite3.connect(':memory:')
    assert settlement.read_receipt_settlement_rollup_by_project(missing, SINCE, BOUNDARY) == {}
    missing.close()


def test_grouped_settlement_discloses_same_timestamp_evidence_as_legacy():
    from spendguard.store.spend_search.call_time_disclosure import get_call_time_disclosure
    from spendguard.store.spend_search.ledger_read import _attach_ledger_direct_call_time_disclosure
    from spendguard.store.spend_search import bind_ledger_time_bound, normalize_ledger_time_bound

    connection = grouped_settlement_fixture('input_cost_floor_nano')
    legacy = _attach_ledger_direct_call_time_disclosure(
        {}, connection, 'since', '>=', normalize_ledger_time_bound(SINCE, 'since'), bind_ledger_time_bound)
    grouped = settlement.read_receipt_settlement_rollup_by_project(connection, SINCE, BOUNDARY)
    assert get_call_time_disclosure(grouped) == get_call_time_disclosure(legacy)
    for value in grouped.values():
        assert get_call_time_disclosure(value) == get_call_time_disclosure(legacy)
    connection.close()


def test_grouped_settlement_project_ranges_preserve_raw_keys():
    connection = grouped_settlement_fixture('input_cost_floor_nano')
    connection.executemany('INSERT INTO calls VALUES (?,?,?,?)', [
        ('2020-01-04', ' Alpha ', 0, 2), ('2020-01-04', 'Alpha', 0, 4),
        ('2020-01-04', 'alpha ', 0, 8)])
    expected = settlement.read_receipt_settlement_rollup_by_project(connection, SINCE, BOUNDARY)
    combined = {}
    for bounds in ((None, 'Alpha'), ('Alpha', 'alpha'), ('alpha', None)):
        part = settlement.read_receipt_settlement_rollup_by_project(
            connection, SINCE, BOUNDARY, project_bounds=bounds)
        assert not combined.keys() & part.keys()
        combined.update(part)
    assert combined == expected
    connection.close()


def test_grouped_settlement_slice_json_preserves_disclosure():
    import json
    from spendguard.manage.admission import encode_receipt_settlement_slice, decode_receipt_settlement_slice
    from spendguard.store.spend_search import get_call_time_disclosure
    connection = grouped_settlement_fixture('input_cost_floor_nano')
    original = settlement.read_receipt_settlement_rollup_by_project(connection, SINCE, BOUNDARY)
    encoded = encode_receipt_settlement_slice({'window': original})
    for checkpoint in (encoded, json.loads(json.dumps(encoded))):
        restored = decode_receipt_settlement_slice(checkpoint)['window']
        assert restored == original
        assert get_call_time_disclosure(restored) == get_call_time_disclosure(original)
        for project in original:
            assert get_call_time_disclosure(restored[project]) == get_call_time_disclosure(original[project])
    connection.close()


if __name__ == '__main__':
    test_grouped_settlement_matches_project_reads()
    test_grouped_settlement_respects_readiness_and_missing_schema()
    test_grouped_settlement_discloses_same_timestamp_evidence_as_legacy()
    test_grouped_settlement_project_ranges_preserve_raw_keys()
    test_grouped_settlement_slice_json_preserves_disclosure()
