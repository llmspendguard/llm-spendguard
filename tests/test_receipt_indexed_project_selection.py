"""Single-project rollup reads preserve raw settlement and normalized spend keys."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)

from test_receipt_settlement_grouped_projection import grouped_settlement_fixture, SINCE, BOUNDARY
from spendguard.store.money_ledger import ledger_receipt_settlement_rollup as settlement
import pytest

SELECTED_PROJECT = 'Indexed Project'
OTHER_PROJECT = 'Indexed Neighbor'


def test_receipt_selected_settlement_waits_for_project_index():
    connection = grouped_settlement_fixture('input_cost_floor_nano')
    with pytest.raises(settlement.ReceiptRollupNotReady, match='project settlement index pending'):
        settlement.read_receipt_settlement_rollup_by_project(
            connection, SINCE, BOUNDARY, selected_project=SELECTED_PROJECT)
    connection.close()


def test_receipt_selected_settlement_uses_exact_raw_project():
    connection = grouped_settlement_fixture('input_cost_floor_nano')
    connection.executemany('INSERT INTO calls VALUES (?,?,?,?)', [
        (BOUNDARY, ' Alpha ', 0, 2), (BOUNDARY, 'Alpha', 0, 4)])
    connection.execute(f'CREATE INDEX {settlement.RECEIPT_SETTLEMENT_TABLE}_project_day '
                       f'ON {settlement.RECEIPT_SETTLEMENT_TABLE}(project,day)')
    expected = settlement.read_receipt_settlement_rollup_by_project(connection, SINCE, BOUNDARY)
    selected = settlement.read_receipt_settlement_rollup_by_project(
        connection, SINCE, BOUNDARY, selected_project=' Alpha ')
    assert selected == {' Alpha ': expected[' Alpha ']}
    connection.close()


def test_receipt_selected_spend_matches_grouped_measures():
    import datetime
    from spendguard.manage.admission import budget
    from spendguard.analyze.spend_reporting.receipt_tally import _windows
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup

    today, week, month = _windows()
    yesterday = (datetime.date.fromisoformat(today) - datetime.timedelta(days=1)).isoformat()
    windows = {'today': today, 'week': week, 'month': month}
    for project in (SELECTED_PROJECT, OTHER_PROJECT):
        for day in (yesterday, today):
            budget._record_spend_event(provider='fixture', model=None, kind='realtime', cost='1.25',
                                       source='fixture', dedup_key=f'{project}-{day}', project=project,
                                       occurred_at=day + 'T12:00:00+00:00')
    complete_receipt_fixture_rollup()
    expected = budget.receipt_grouped_project_spend_measures([SELECTED_PROJECT], windows)
    actual = budget.receipt_grouped_project_spend_measures([SELECTED_PROJECT], windows,
                                                           selected_project=SELECTED_PROJECT)
    assert actual == expected
    with budget.budget_projection_reader() as ledger:
        rows = ledger.receipt_all_project_detail_rows(month, selected_project=SELECTED_PROJECT.lower())
        assert set(rows) == {SELECTED_PROJECT.lower()}
        plan = ledger._conn.execute(
            'EXPLAIN QUERY PLAN SELECT * FROM spend_daily_project_rollup '
            'WHERE project_primary=? AND day>=? AND day<?', (SELECTED_PROJECT, month, today)).fetchall()
        assert any('project_day' in row[-1] for row in plan), plan


if __name__ == '__main__':
    test_receipt_selected_settlement_waits_for_project_index()
    test_receipt_selected_settlement_uses_exact_raw_project()
    test_receipt_selected_spend_matches_grouped_measures()
