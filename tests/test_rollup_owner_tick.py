"""Closed-day maintenance survives the process that owns a tick."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from _private_module_time import ledger_budget_clock, private_module_time

from test_ledger_daily_rollup import daily_guard_fixture, daily_guard_verified_cache

ROLLUP_FAKE_CLOCK_ORIGIN = 2 ** 40
ROLLUP_REAL_CLOCK_BOUNDARY_SEED = 125.183499863
ROLLUP_TICK_SECONDS = 10.0
ROLLUP_TICK_CHILD = """
import json, sys, time
from unittest.mock import patch
from spendguard.manage.token_operations import lane_queue
record = lane_queue.run_recorded_background_maintenance
def run_rollup_only(name, operation, **kwargs):
    if name == 'closed_day_rollup_backfill':
        return record(name, operation)
with patch.object(lane_queue.config, 'db_path', return_value=sys.argv[1]), \\
     patch.object(lane_queue, '_acquire_drain_lock', return_value=1), \\
     patch.object(lane_queue, '_release_drain_lock'), \\
     patch.object(lane_queue, 'maintain_ledger_space_report'), \\
     patch.object(lane_queue, 'run_recorded_background_maintenance', side_effect=run_rollup_only):
    errors = lane_queue.run_queue_background_maintenance(deadline_at=time.monotonic() + float(sys.argv[2]))
    assert not errors, errors
    print(json.dumps(lane_queue.read_background_maintenance_status()['latest']['closed_day_rollup_backfill']['result']))
"""

ROLLUP_EXIT_PROOF_CHILD = """
import sys, threading, time
from unittest.mock import patch
from spendguard import config, ledger
from spendguard.analyze import spend_reporting
from spendguard.manage.token_operations import lane_queue
from spendguard.store.money_ledger import ledger_daily_rollup as daily

database, day, source, amount, timeout, audit_thread_name = sys.argv[1:]
writer = ledger.SpendLedger(database, owned_connection=config.open_ledger_connection(database))
writer.record_event({'source': source, 'day': day, 'realtime_usd': amount})
entered = threading.Event()
release = threading.Event()
original_audit = daily.rollup_fingerprint_audit
def blocked_daemon_audit(context, **kwargs):
    if threading.current_thread() is not threading.main_thread():
        entered.set()
        release.wait()
    return original_audit(context, **kwargs)
def schedule_receipt(**_kwargs):
    daily.schedule_rollup_fingerprint_audit(database)
    workers = [worker for worker in threading.enumerate() if worker.name == audit_thread_name]
    if workers:
        assert entered.wait(float(timeout)), 'daemon never entered audit'
    return {}
def run_proof_operations(name, operation, **kwargs):
    if name in ('closed_day_rollup_backfill', 'receipt_render_snapshot'):
        return operation()
with patch.object(daily, 'rollup_fingerprint_audit', side_effect=blocked_daemon_audit), \\
     patch.object(spend_reporting, 'refresh_receipt_render_snapshot', side_effect=schedule_receipt), \\
     patch.object(lane_queue.config, 'db_path', return_value=database), \\
     patch.object(lane_queue, '_acquire_drain_lock', return_value=1), \\
     patch.object(lane_queue, '_release_drain_lock'), \\
     patch.object(lane_queue, 'read_background_maintenance_status', return_value={}), \\
     patch.object(lane_queue, 'maintain_ledger_space_report'), \\
     patch.object(lane_queue, 'run_recorded_background_maintenance', side_effect=run_proof_operations):
    assert not lane_queue.run_queue_background_maintenance(deadline_at=time.monotonic() + float(timeout))
"""

ROLLUP_PROOF_EVENT_SOURCE = "daemon-tick-proof"
ROLLUP_PROOF_CLOSED_DAY = "2000-01-01"
ROLLUP_PROOF_EVENT_AMOUNT = "1"
ROLLUP_PROOF_AUDIT_CURSOR_TABLE = "rollup_audit_cursor"
ROLLUP_PROOF_AUDIT_THREAD_NAME = "spendguard-rollup-fingerprint-audit"


@contextmanager
def controlled_rollup_tick_clock():
    from spendguard.store.money_ledger import ledger, ledger_daily_rollup, ledger_push_rollup
    origin = time.monotonic()
    monotonic = lambda: origin
    with ExitStack() as patches, ledger_budget_clock(monotonic):
        for module in (ledger, ledger_daily_rollup, ledger_push_rollup):
            patches.enter_context(patch.object(module, 'time', private_module_time(module, monotonic=monotonic)))
        yield origin + ROLLUP_TICK_SECONDS


def test_rollup_owner_audit_survives_tick_process_exit():
    with tempfile.TemporaryDirectory() as scratch:
        database = os.path.join(scratch, 'ledger.sqlite')
        subprocess.run([sys.executable, '-c', ROLLUP_EXIT_PROOF_CHILD, database, ROLLUP_PROOF_CLOSED_DAY,
                        ROLLUP_PROOF_EVENT_SOURCE, ROLLUP_PROOF_EVENT_AMOUNT, str(ROLLUP_TICK_SECONDS),
                        ROLLUP_PROOF_AUDIT_THREAD_NAME],
                       env=os.environ.copy(), check=True)
        with sqlite3.connect(database) as connection:
            persisted = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (ROLLUP_PROOF_AUDIT_CURSOR_TABLE,)).fetchone()
        assert persisted, 'audit progress was lost when the tick process exited'


def test_rollup_tick_persists_progress_after_process_exit():
    from spendguard.store.money_ledger.ledger_receipt_est_rollup import RECEIPT_EST_STATE_TABLE
    with daily_guard_fixture() as (writer, _days):
        completed = subprocess.run([sys.executable, "-c", ROLLUP_TICK_CHILD, str(writer.db_path),
                                    str(ROLLUP_TICK_SECONDS)], env=os.environ.copy(),
                                   check=True, capture_output=True, text=True)
        result = json.loads(completed.stdout.splitlines()[-1])
        assert result["days_backfilled"] > 0, result
        state = writer._conn.execute(f"SELECT cursor, frontier FROM {RECEIPT_EST_STATE_TABLE}").fetchone()
        assert state is not None and any(state), state


def test_rollup_owner_repairs_a_dirty_daily_memo():
    from spendguard.store.money_ledger import maintain_closed_day_rollups
    from spendguard.store.money_ledger.ledger_daily_rollup import ROLLUP_DIRTY_DAY_TABLE, ROLLUP_DAY_FINGERPRINT_TABLE
    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        day = days[-1]
        writer._conn.execute(f"UPDATE {ROLLUP_DAY_FINGERPRINT_TABLE} SET fingerprint=? WHERE day=?", ('invalid', day))
        writer._conn.commit()
        assert writer._conn.execute(f'SELECT 1 FROM {ROLLUP_DIRTY_DAY_TABLE} WHERE day=?', (day,)).fetchone()
        with controlled_rollup_tick_clock() as deadline:
            maintain_closed_day_rollups(writer.db_path, deadline_at=deadline)
        assert not writer._conn.execute(f'SELECT 1 FROM {ROLLUP_DIRTY_DAY_TABLE} WHERE day=?', (day,)).fetchone()
        assert writer._conn.execute(f'SELECT fingerprint FROM {ROLLUP_DAY_FINGERPRINT_TABLE} WHERE day=?', (day,)).fetchone()[0] != 'invalid'


def test_rollup_owner_defers_wrapped_audit_deadline(clock_origin=ROLLUP_FAKE_CLOCK_ORIGIN):
    from spendguard.store.money_ledger import ledger_daily_rollup as daily
    from spendguard.store.money_ledger import ledger, ledger_push_rollup
    from spendguard.store.money_ledger import maintain_closed_day_rollups
    clock = SimpleNamespace(now=clock_origin)
    deadline = clock.now + ROLLUP_TICK_SECONDS

    def interrupt_audit(*_args, **_kwargs):
        clock.now = deadline
        error = sqlite3.OperationalError('interrupted')
        error.maintenance_deadline_interrupted = True
        error.maintenance_deadline_at = deadline
        raise RuntimeError('snapshot interrupted') from error

    with daily_guard_fixture() as (writer, _days), \
            ledger_budget_clock(lambda: clock.now), \
            patch.object(ledger, 'time', private_module_time(ledger, monotonic=lambda: clock.now)), \
            patch.object(ledger_push_rollup, 'time', private_module_time(ledger_push_rollup, monotonic=lambda: clock.now)), \
            patch.object(daily, 'time', private_module_time(daily, monotonic=lambda: clock.now)), \
            patch.object(daily, 'rollup_fingerprint_audit', side_effect=interrupt_audit):
        result = maintain_closed_day_rollups(writer.db_path, deadline_at=deadline)
        assert result['status'] == 'deferred', result
        assert result['seconds'] == deadline - clock_origin, result


def test_rollup_owner_fake_clock_ignores_real_clock_boundary():
    """The exact tick survives a real clock seed across a float exponent boundary."""
    test_rollup_owner_defers_wrapped_audit_deadline(ROLLUP_REAL_CLOCK_BOUNDARY_SEED)


def test_rollup_owner_defers_writer_deadline():
    from spendguard.store.money_ledger import (maintain_closed_day_rollups, ledger_daily_rollup,
                                               ledger_push_rollup, ledger_receipt_est_rollup)
    from spendguard.store.spend_search import LedgerQueryDeadline
    with daily_guard_fixture() as (writer, _days), \
            patch.object(ledger_receipt_est_rollup, 'maintain_receipt_est_rollup',
                         side_effect=LedgerQueryDeadline(ROLLUP_TICK_SECONDS)):
        result = maintain_closed_day_rollups(writer.db_path, deadline_at=time.monotonic() + ROLLUP_TICK_SECONDS)
        assert result['status'] == 'deferred', result
    with daily_guard_fixture() as (writer, _days):
        maintain_closed_day_rollups(writer.db_path, deadline_at=time.monotonic() + ROLLUP_TICK_SECONDS)
        with patch.object(ledger_receipt_est_rollup, 'maintain_receipt_est_rollup', return_value=True), \
                patch.object(ledger_push_rollup, 'maintain_push_rollup', return_value=True), \
                patch.object(ledger_daily_rollup, 'rollup_fingerprint_audit',
                             side_effect=LedgerQueryDeadline(ROLLUP_TICK_SECONDS)):
            result = maintain_closed_day_rollups(writer.db_path, deadline_at=time.monotonic() + ROLLUP_TICK_SECONDS)
            assert result['status'] == 'deferred', result


def test_rollup_audit_writer_admissions_share_tick_deadline():
    from spendguard.store.money_ledger import ledger_daily_rollup as daily
    from spendguard.store.money_ledger import ledger_writer_accessors
    with daily_guard_fixture() as (writer, days):
        original_write = ledger_writer_accessors.run_wired_ledger_write
        with controlled_rollup_tick_clock() as deadline, \
                patch.object(daily, '_next_rollup_audit_day', side_effect=[(days[-1], False), (None, False)]), \
                patch.object(ledger_writer_accessors, 'run_wired_ledger_write', wraps=original_write) as writes:
            assert daily.rollup_fingerprint_audit(writer, force=True, deadline_at=deadline)
        deadlines = [call.kwargs['deadline_at'] for call in writes.call_args_list]
        assert len(deadlines) == 3, deadlines
        assert deadlines[0] <= deadline and all(value == deadlines[0] for value in deadlines)


def test_rollup_backfills_use_admitted_writer_with_tick_deadline():
    from spendguard.store.money_ledger import ledger_daily_rollup as daily, ledger_push_rollup as push
    from spendguard.store.money_ledger import ledger_writer_accessors
    from spendguard.store.money_ledger.ledger import _DecSum
    with daily_guard_fixture() as (writer, _days):
        context = daily._ROLLUP_AUDIT_CONTEXTS[os.path.realpath(writer.db_path)]
        boundary = daily.reporting_rollup_open_day(writer._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
        deadline = time.monotonic() + ROLLUP_TICK_SECONDS
        original_write = ledger_writer_accessors.run_wired_ledger_write
        with patch.object(ledger_writer_accessors, 'run_wired_ledger_write', wraps=original_write) as writes:
            push.maintain_push_rollup(context, boundary, deadline, daily.ROLLUP_AUDIT_DAYS_PER_TICK)
            assert writes.call_count >= 2
            assert all(call.kwargs['deadline_at'] == deadline for call in writes.call_args_list)
            writes.reset_mock()
            daily.rebuild_dirty_daily_rollup_days(context, boundary, deadline, _DecSum)
            assert writes.call_count >= 1
            assert all(call.kwargs['deadline_at'] == deadline for call in writes.call_args_list)


def test_receipt_rollup_scope_refuses_closed_day_dirtied_after_readiness():
    from spendguard.store.money_ledger import (ReceiptRollupNotReady, maintain_closed_day_rollups,
                                                receipt_closed_days_ready, require_ready_receipt_rollups)
    with daily_guard_fixture() as (writer, days):
        with controlled_rollup_tick_clock() as deadline:
            maintain_closed_day_rollups(writer.db_path, deadline_at=deadline)
        assert receipt_closed_days_ready(writer)
        writer._conn.execute('UPDATE spend_events SET conv_id=conv_id WHERE day=?', (days[-1],))
        writer._conn.commit()
        for operation in (lambda: writer.receipt_rollup_groups(days[-1], days[0]), writer.receipt_activity_groups):
            with require_ready_receipt_rollups():
                try:
                    operation()
                except ReceiptRollupNotReady:
                    pass
                else:
                    raise AssertionError('dirty closed day did not defer')


def test_receipt_rollup_scope_accepts_empty_uninitialized_ledger():
    from spendguard.store.money_ledger import require_ready_receipt_rollups
    from spendguard.store.money_ledger.ledger_receipt_est_rollup import RECEIPT_EST_STATE_TABLE
    with daily_guard_fixture() as (writer, days):
        writer._conn.execute("DELETE FROM spend_events")
        writer._conn.execute(f"DROP TABLE IF EXISTS {RECEIPT_EST_STATE_TABLE}")
        writer._conn.commit()
        with require_ready_receipt_rollups():
            assert writer.receipt_rollup_groups(days[-1], days[0]) == []
            assert writer.receipt_activity_groups() == ([], {})


def test_receipt_rollup_scope_accepts_open_day_without_maintenance():
    from spendguard.store.money_ledger import receipt_closed_days_ready, require_ready_receipt_rollups
    from spendguard.store.money_ledger.ledger_daily_rollup import reporting_rollup_open_day
    from spendguard.store.money_ledger.ledger_receipt_est_rollup import RECEIPT_EST_STATE_TABLE
    with daily_guard_fixture() as (writer, _days):
        writer._conn.execute("DELETE FROM spend_events")
        writer._conn.execute(f"DROP TABLE IF EXISTS {RECEIPT_EST_STATE_TABLE}")
        writer._conn.commit()
        today = reporting_rollup_open_day(writer._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
        writer.record_event({'source': ROLLUP_PROOF_EVENT_SOURCE, 'day': today,
                             'realtime_usd': ROLLUP_PROOF_EVENT_AMOUNT})
        assert receipt_closed_days_ready(writer)
        with require_ready_receipt_rollups():
            projects, intents = writer.receipt_activity_groups()
            assert projects or intents


def test_receipt_rollup_scope_accepts_fully_covered_cursor():
    from spendguard.store.money_ledger import maintain_closed_day_rollups, receipt_closed_days_ready, require_ready_receipt_rollups
    from spendguard.store.money_ledger.ledger_receipt_est_rollup import RECEIPT_EST_STATE_TABLE
    with daily_guard_fixture() as (writer, days):
        with controlled_rollup_tick_clock() as deadline:
            maintain_closed_day_rollups(writer.db_path, deadline_at=deadline)
        expected = writer.receipt_activity_groups()
        writer._conn.execute(f"UPDATE {RECEIPT_EST_STATE_TABLE} SET cursor=?, frontier=NULL WHERE singleton=1", (days[1],))
        writer._conn.commit()
        assert receipt_closed_days_ready(writer)
        with require_ready_receipt_rollups():
            assert writer.receipt_activity_groups() == expected


if __name__ == "__main__":
    test_rollup_owner_audit_survives_tick_process_exit()
    test_rollup_tick_persists_progress_after_process_exit()
    test_rollup_owner_repairs_a_dirty_daily_memo()
    test_rollup_owner_defers_wrapped_audit_deadline()
    test_rollup_owner_fake_clock_ignores_real_clock_boundary()
    test_rollup_owner_defers_writer_deadline()
    test_rollup_audit_writer_admissions_share_tick_deadline()
    test_rollup_backfills_use_admitted_writer_with_tick_deadline()
    test_receipt_rollup_scope_refuses_closed_day_dirtied_after_readiness()
    test_receipt_rollup_scope_accepts_empty_uninitialized_ledger()
    test_receipt_rollup_scope_accepts_open_day_without_maintenance()
    test_receipt_rollup_scope_accepts_fully_covered_cursor()
