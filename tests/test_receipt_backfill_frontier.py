"""Backfill exposes each projection frontier and keeps partial receipts untouched."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)

import sqlite3
import tempfile
import time
import pytest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard.store.money_ledger import ledger_daily_rollup
from spendguard.manage.token_operations import lane_queue
from spendguard.analyze import spend_reporting


def test_rollup_frontier_counts_every_projection():
    connection = sqlite3.connect(':memory:')
    connection.executescript('''
        CREATE TABLE spend_events(day TEXT);
        INSERT INTO spend_events VALUES ('2020-01-01'),('2020-01-02'),('2020-01-02');
        CREATE TABLE calls(ts TEXT);
        INSERT INTO calls VALUES ('2020-01-01T12:00:00'),('2020-01-03T12:00:00'),('2020-01-03T13:00:00');
        CREATE TABLE est_state(singleton INTEGER, cursor TEXT, frontier TEXT);
        INSERT INTO est_state VALUES (1,NULL,'2020-01-04');
        CREATE TABLE est_dirty(day TEXT);
        CREATE TABLE project_state(singleton INTEGER, cursor TEXT, frontier TEXT);
        INSERT INTO project_state VALUES (1,'2020-01-01',NULL);
        CREATE TABLE project_dirty(day TEXT);
        CREATE TABLE settlement_state(singleton INTEGER, cursor TEXT, frontier TEXT);
        INSERT INTO settlement_state VALUES (1,NULL,NULL);
        CREATE TABLE settlement_dirty(day TEXT);
    ''')
    projections = [('receipt_est', 'est_state', 'est_dirty', 'spend_events', 'day'),
                   ('project_spend', 'project_state', 'project_dirty', 'spend_events', 'day'),
                   ('settlement', 'settlement_state', 'settlement_dirty', 'calls', 'ts')]
    status = ledger_daily_rollup.summarize_closed_day_projection_frontiers(connection, '2020-01-04', projections)
    assert status['days_remaining'] == 3
    assert status['frontier'] == {'kind': 'project_spend', 'day': '2020-01-02'}
    assert status['rollups']['settlement']['days_remaining'] == 2
    connection.execute('DROP TABLE settlement_dirty')
    status = ledger_daily_rollup.summarize_closed_day_projection_frontiers(connection, '2020-01-04', projections)
    assert status['rollups']['settlement']['days_remaining'] == 2


def test_frontier_queries_bind_normalized_time_bounds():
    connection = sqlite3.connect(':memory:')
    connection.executescript("CREATE TABLE spend_events(day TEXT); INSERT INTO spend_events VALUES ('2020-01-02');")
    projections = [('receipt_est', 'est_state', 'est_dirty', 'spend_events', 'day')]
    binder = ledger_daily_rollup.bind_ledger_time_bound
    for reader in (ledger_daily_rollup.summarize_closed_day_projection_frontiers,
                   ledger_daily_rollup.first_closed_day_projection_frontier):
        with patch.object(ledger_daily_rollup, 'bind_ledger_time_bound', wraps=binder) as bound:
            reader(connection, '2020-01-04', projections)
            assert {str(call.args[0]) for call in bound.call_args_list} == {'', '2020-01-04'}
    connection.close()


def test_frontier_survives_interrupted_day_count():
    connection = sqlite3.connect(':memory:')
    connection.executescript("CREATE TABLE spend_events(day TEXT); CREATE INDEX event_days ON spend_events(day);"
                             "INSERT INTO spend_events VALUES ('2020-01-02');")
    settings = SimpleNamespace(open_ledger_maintenance_connection=Mock(return_value=connection))
    error = sqlite3.OperationalError('database is locked')
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    progress = {'days_remaining': None}
    projections = [('receipt_est', 'est_state', 'est_dirty', 'spend_events', 'day')]
    with patch.object(ledger_daily_rollup, 'summarize_closed_day_projection_frontiers', side_effect=error):
        try:
            ledger_daily_rollup.capture_closed_day_frontier(SimpleNamespace(_daily_rollup_settings=settings), 'fixture',
                                                            '2020-01-04', time.monotonic() + 30, projections, progress, 1000)
        except sqlite3.OperationalError as caught:
            assert caught is error
        else:
            raise AssertionError('SQLite contention must propagate as an error')
    assert progress['frontier'] == {'kind': 'receipt_est', 'day': '2020-01-02'}
    assert progress['days_remaining'] is None


def test_incomplete_backfill_defers_receipt_without_touching_partial():
    deferred = {'status': 'deferred', 'days_remaining': 2,
                'frontier': {'kind': 'project_spend', 'day': '2020-01-02'}}
    recorded = []
    def run_selected(name, operation):
        if name == 'closed_day_rollup_backfill':
            return deferred
        if name == 'receipt_render_snapshot':
            return operation()
    with patch.object(lane_queue, '_acquire_drain_lock', return_value=1), \
         patch.object(lane_queue, '_release_drain_lock'), \
         patch.object(lane_queue, 'read_background_maintenance_status', return_value={'latest': {}}), \
         patch.object(lane_queue, 'maintain_ledger_space_report'), \
         patch.object(lane_queue, 'run_recorded_background_maintenance', side_effect=run_selected), \
         patch.object(lane_queue, 'record_background_maintenance_outcome', side_effect=lambda *args: recorded.append(args)), \
         patch.object(spend_reporting, 'refresh_receipt_render_snapshot') as refresh:
        lane_queue.run_queue_background_maintenance()
    refresh.assert_not_called()
    result = next(args[1] for args in recorded if args[0] == 'receipt_render_snapshot')
    assert result['reason'] == 'rollup_backfill_incomplete'
    assert result['frontier'] == deferred['frontier']


def test_completed_backfill_resumes_receipt():
    def run_selected(name, operation):
        if name == 'closed_day_rollup_backfill':
            return {'status': 'complete'}
        if name == 'receipt_render_snapshot':
            return operation()
    with patch.object(lane_queue, '_acquire_drain_lock', return_value=1), \
         patch.object(lane_queue, '_release_drain_lock'), \
         patch.object(lane_queue, 'read_background_maintenance_status', return_value={'latest': {}}), \
         patch.object(lane_queue, 'maintain_ledger_space_report'), \
         patch.object(lane_queue, 'run_recorded_background_maintenance', side_effect=run_selected), \
         patch.object(spend_reporting, 'refresh_receipt_render_snapshot') as refresh:
        lane_queue.run_queue_background_maintenance()
        refresh.assert_called_once()


def test_completed_receipt_backfill_publishes_during_audit_timeout():
    def run_selected(name, operation):
        if name == 'closed_day_rollup_backfill':
            return {'status': 'deferred', 'reason': 'deadline', 'days_remaining': 0,
                    'frontier': None, 'receipt_backfill_complete': True}
        if name == 'receipt_render_snapshot':
            return operation()
    with patch.object(lane_queue, '_acquire_drain_lock', return_value=1), \
         patch.object(lane_queue, '_release_drain_lock'), \
         patch.object(lane_queue, 'read_background_maintenance_status', return_value={'latest': {}}), \
         patch.object(lane_queue, 'maintain_ledger_space_report'), \
         patch.object(lane_queue, 'run_recorded_background_maintenance', side_effect=run_selected), \
         patch.object(spend_reporting, 'refresh_receipt_render_snapshot') as refresh:
        lane_queue.run_queue_background_maintenance()
    refresh.assert_called_once()


def test_busy_backfill_propagates_error():
    error = sqlite3.OperationalError('database is locked')
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    from spendguard.store.money_ledger import ledger_receipt_est_rollup
    settings = SimpleNamespace(spend_daily_rollup_reporting_timezone=lambda: 'UTC')
    ledger_class = SimpleNamespace(_daily_rollup_settings=settings, _daily_rollup_money_columns={},
                                   _daily_rollup_nano_expression=Mock(), _COUNTABLE='1')
    with tempfile.NamedTemporaryFile() as ledger_file, \
         patch.object(ledger_daily_rollup, 'capture_closed_day_frontier'), \
         patch.object(ledger_receipt_est_rollup, 'maintain_receipt_est_rollup', side_effect=error):
        with pytest.raises(sqlite3.OperationalError) as caught:
            ledger_daily_rollup.advance_closed_day_rollup_maintenance(
                ledger_file.name, ledger_class, None, deadline_at=time.monotonic() + 30)
    assert caught.value is error


def test_frontier_survives_backfill_deadline_and_summary_contention():
    from spendguard.store.money_ledger import ledger_receipt_est_rollup
    clock = [10.0]
    connection = sqlite3.connect(':memory:')
    settings = SimpleNamespace(spend_daily_rollup_reporting_timezone=lambda: 'UTC',
                               open_ledger_maintenance_connection=Mock(return_value=connection))
    ledger_class = SimpleNamespace(_daily_rollup_settings=settings, _daily_rollup_money_columns={},
                                   _daily_rollup_nano_expression=Mock(), _COUNTABLE='1')
    frontier = {'days_remaining': 2, 'frontier': {'kind': 'project_spend', 'day': '2020-01-02'}}
    def exhaust_budget(*args):
        clock[0] = 100.0
        return False
    with tempfile.NamedTemporaryFile() as ledger_file, \
         patch.object(ledger_daily_rollup, "time", private_module_time(
                 ledger_daily_rollup, monotonic=lambda: clock[0])), \
         patch.object(ledger_daily_rollup, 'summarize_closed_day_projection_frontiers', return_value=frontier), \
         patch.object(ledger_receipt_est_rollup, 'maintain_receipt_est_rollup', side_effect=exhaust_budget):
        result = ledger_daily_rollup.advance_closed_day_rollup_maintenance(
            ledger_file.name, ledger_class, None, deadline_at=50.0)
    assert result['frontier'] == frontier['frontier']

    error = sqlite3.OperationalError('database is locked')
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    settings.open_ledger_maintenance_connection = Mock(side_effect=error)
    with tempfile.NamedTemporaryFile() as ledger_file, \
         patch.object(ledger_receipt_est_rollup, 'maintain_receipt_est_rollup', return_value=False):
        with pytest.raises(sqlite3.OperationalError) as caught:
            ledger_daily_rollup.advance_closed_day_rollup_maintenance(
                ledger_file.name, ledger_class, None, deadline_at=time.monotonic() + 30)
    assert caught.value is error


def test_frontier_read_failure_does_not_starve_backfill():
    from spendguard.store.money_ledger import ledger_receipt_est_rollup
    clock = [10.0]
    settings = SimpleNamespace(spend_daily_rollup_reporting_timezone=lambda: 'UTC')
    ledger_class = SimpleNamespace(_daily_rollup_settings=settings, _daily_rollup_money_columns={},
                                   _daily_rollup_nano_expression=Mock(), _COUNTABLE='1')
    def interrupted_status(_context, _path, _boundary, _deadline, _projections, progress, _steps):
        clock[0] += 1.0
        progress.update({'reason': 'deadline'})
    with tempfile.NamedTemporaryFile() as ledger_file, \
         patch.object(ledger_daily_rollup, "time", private_module_time(
                 ledger_daily_rollup, monotonic=lambda: clock[0])), \
         patch.object(ledger_daily_rollup, 'capture_closed_day_frontier', side_effect=interrupted_status), \
         patch.object(ledger_receipt_est_rollup, 'maintain_receipt_est_rollup', return_value=False) as maintain:
        ledger_daily_rollup.advance_closed_day_rollup_maintenance(
            ledger_file.name, ledger_class, None, deadline_at=50.0)
    maintain.assert_called_once()


def test_rollup_audit_read_timeout_is_recorded():
    from spendguard.store.money_ledger import ledger_receipt_est_rollup, ledger_project_spend_rollup, ledger_project_est_rollup
    from spendguard.store.money_ledger import ledger_receipt_settlement_rollup, ledger_push_rollup
    from spendguard.store.spend_search import LedgerReadTimeout
    settings = SimpleNamespace(spend_daily_rollup_reporting_timezone=lambda: 'UTC')
    ledger_class = SimpleNamespace(_daily_rollup_settings=settings, _daily_rollup_money_columns={},
                                   _daily_rollup_nano_expression=Mock(), _COUNTABLE='1')
    def completed_frontier(_context, _path, _boundary, _deadline, _projections, progress, _steps):
        progress.update({'days_remaining': 0, 'frontier': None})
        return True
    with tempfile.NamedTemporaryFile() as ledger_file, \
         patch.object(ledger_daily_rollup, 'capture_closed_day_frontier', side_effect=completed_frontier), \
         patch.object(ledger_receipt_est_rollup, 'maintain_receipt_est_rollup', return_value=True), \
         patch.object(ledger_project_spend_rollup, 'maintain_project_spend_rollup', return_value=True), \
         patch.object(ledger_project_est_rollup, 'maintain_project_est_rollup', return_value=True), \
         patch.object(ledger_receipt_settlement_rollup, 'maintain_receipt_settlement_rollup', return_value=True), \
         patch.object(ledger_push_rollup, 'maintain_push_rollup', return_value=True), \
         patch.object(ledger_daily_rollup, 'rollup_fingerprint_audit', side_effect=LedgerReadTimeout(1)):
        result = ledger_daily_rollup.advance_closed_day_rollup_maintenance(
            ledger_file.name, ledger_class, None, deadline_at=time.monotonic() + 30)
    assert result['status'] == 'deferred'
    assert result['reason'] == 'deadline'
    assert 'wall-clock budget' in result['detail']
    assert result['operation'] == 'rollup_fingerprint_audit'
    assert result['receipt_backfill_complete'] is True


if __name__ == '__main__':
    test_rollup_frontier_counts_every_projection()
    test_frontier_queries_bind_normalized_time_bounds()
    test_frontier_survives_interrupted_day_count()
    test_incomplete_backfill_defers_receipt_without_touching_partial()
    test_busy_backfill_propagates_error()
    test_completed_backfill_resumes_receipt()
    test_completed_receipt_backfill_publishes_during_audit_timeout()
    test_frontier_survives_backfill_deadline_and_summary_contention()
    test_frontier_read_failure_does_not_starve_backfill()
    test_rollup_audit_read_timeout_is_recorded()
