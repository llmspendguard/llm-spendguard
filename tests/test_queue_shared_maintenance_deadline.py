"""The queue owner passes one deadline to its maintenance work."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import tempfile
import time
import sqlite3
import contextlib
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from spendguard.manage.token_operations import lane_queue
from spendguard.interface.cli import manage_lane_queue_cli
from _runner_budget_calibration import scaled_test_hang_guard_seconds

SHARED_TICK_SECONDS = 1.0
BOUNDED_UNIT_SECONDS = 0.25
SNAPSHOT_TEST_MONOTONIC_SECONDS = 0.0


def test_queue_defers_all_steps_after_the_first_unit_spends_deadline():
    clock = SimpleNamespace(now=0.0)
    deadline = SHARED_TICK_SECONDS
    executed = []

    def consume_budget(**_kwargs):
        clock.now = deadline + BOUNDED_UNIT_SECONDS
        executed.append("ledger_space")

    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)), \
            patch.object(lane_queue, "time", SimpleNamespace(monotonic=lambda: clock.now)), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "maintain_ledger_space_report", side_effect=consume_budget), \
            patch.object(lane_queue, "maintain_retired_ledger_storage", return_value={}) as ledger_work, \
            patch("spendguard.platform.run_scheduled_home_reclaim", return_value={}) as reclaim, \
            patch.object(lane_queue, "run_archive_index_maintenance_batches", return_value={}), \
            patch("spendguard.manage.admission.retain_verified_full_snapshots", return_value={}) as retention, \
            patch("spendguard.analyze.spend_reporting.refresh_receipt_render_snapshot", return_value={}):
        assert not lane_queue.run_queue_background_maintenance(deadline_at=deadline)
        latest = lane_queue.read_background_maintenance_status()["latest"]
    assert executed == ["ledger_space"]
    ledger_work.assert_not_called()
    reclaim.assert_not_called()
    retention.assert_not_called()
    for name in ("ledger", "receipt_render_snapshot", "home_reclaim",
                 "delegate_archive_index_backfill", "true_down_restore_index_backfill",
                 "gate_audit_index_backfill", "legacy_submission_archive_index", "queue_archive_index_backfill"):
        assert latest[name]["result"]["status"] == "deferred", (name, latest.get(name))
    assert "full_snapshot_retention" not in latest
    assert clock.now <= deadline + BOUNDED_UNIT_SECONDS


def test_archive_batches_receive_the_shared_tick_deadline():
    clock = SimpleNamespace(now=0.0)
    tick_deadline = SHARED_TICK_SECONDS
    deadlines = []
    with patch.object(lane_queue, "time", SimpleNamespace(monotonic=lambda: clock.now)), \
            patch.object(lane_queue, "read_background_maintenance_status", return_value={"latest": {}}):
        result = lane_queue.run_archive_index_maintenance_batches(
            lambda deadline: deadlines.append(deadline) or {"complete": True},
            budget_seconds=SHARED_TICK_SECONDS * 2, deadline_at=tick_deadline, pass_deadline=True)
    assert result["complete"]
    assert deadlines == [tick_deadline]


def test_scheduled_reclaim_receives_shared_tick_deadline():
    tick_deadline = SHARED_TICK_SECONDS

    def run_reclaim_step(name, operation, **_kwargs):
        if name == "home_reclaim":
            operation()

    with patch.object(lane_queue, "time", SimpleNamespace(monotonic=lambda: 0.0, time_ns=time.time_ns)), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "maintain_ledger_space_report"), \
            patch.object(lane_queue, "read_background_maintenance_status", return_value={"latest": {}}), \
            patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_reclaim_step), \
            patch("spendguard.platform.run_scheduled_home_reclaim", return_value={}) as reclaim:
        assert not lane_queue.run_queue_background_maintenance(deadline_at=tick_deadline)
    reclaim.assert_called_once_with(deadline_at=tick_deadline)


def test_snapshot_verification_uses_tick_deadline_and_its_own_budget():
    tick_deadline = SHARED_TICK_SECONDS
    snapshot_budget = SHARED_TICK_SECONDS * 3

    def configured_budget(name, default):
        return snapshot_budget if name == "full_snapshot_verification_budget_seconds" else default

    def run_snapshot_step(name, operation, **_kwargs):
        if name == "full_snapshot_retention":
            return operation()
        return {}

    with patch.object(lane_queue, "time", SimpleNamespace(monotonic=lambda: 0.0, time_ns=time.time_ns)), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "_qcfg", side_effect=configured_budget), \
            patch.object(lane_queue, "read_background_maintenance_status", return_value={"latest": {}}), \
            patch.object(lane_queue, "record_background_maintenance_outcome"), \
            patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_snapshot_step), \
            patch("spendguard.manage.admission.retain_verified_full_snapshots",
                  return_value={"status": "deferred", "reason": "verification budget exhausted", "removed": 0}) as retention:
        assert not lane_queue.run_queue_background_maintenance(deadline_at=tick_deadline)
    retention.assert_called_once_with(budget_seconds=snapshot_budget, deadline_at=tick_deadline)


def test_interrupted_snapshot_is_recorded_as_deferral_and_cli_succeeds():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        directory.mkdir()
        snapshots = [directory / f"spend-2026010{day}T000000Z-fixture.db" for day in (1, 2)]
        for snapshot in snapshots:
            with sqlite3.connect(snapshot) as connection:
                connection.execute("CREATE TABLE spend_events (id INTEGER)")
        from spendguard.platform import full_snapshot_retention as retention

        def interrupt_check(_path, _deadline):
            error = sqlite3.OperationalError("interrupted")
            error.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
            raise error

        def run_interrupted_attempt(state_path, _lease):
            retention._execute_full_snapshot_attempt(state_path, checker=interrupt_check)

        def fixture_queue_config(name, default):
            return {"full_snapshot_verification_budget_seconds": SHARED_TICK_SECONDS,
                    "maintenance_tick_budget_seconds": SHARED_TICK_SECONDS}.get(name, default)

        with patch.object(time, "monotonic", return_value=SNAPSHOT_TEST_MONOTONIC_SECONDS), \
                patch.object(retention, "_start_full_snapshot_verifier", side_effect=run_interrupted_attempt), \
                patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch.object(lane_queue, "_qcfg", side_effect=fixture_queue_config), \
                patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
                patch.object(lane_queue, "_release_drain_lock"), \
                patch.object(lane_queue, "queue_management_plan", return_value={"ready_pending": 0}), \
                patch.object(lane_queue, "_overloaded", return_value=False), \
                patch.object(lane_queue, "reclaim_expired_leases", return_value={}), \
                patch.object(lane_queue, "purge", return_value={}), \
                patch.object(lane_queue, "queue_depth", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()):
            result = manage_lane_queue_cli(["--execute", "--no-process", "--json"])
            latest = lane_queue.read_background_maintenance_status()["latest"]
        assert result == 0
        state = retention._read_full_snapshot_verification(home / retention.FULL_SNAPSHOT_VERIFICATION_STATE)
        assert state["attempts"][-1]["outcome"] == "interrupted"
        assert latest["full_snapshot_retention"]["result"]["status"] == "deferred"
        assert all(snapshot.exists() for snapshot in snapshots)


def test_ledger_maintenance_stops_between_batches_at_shared_deadline():
    clock = SimpleNamespace(now=0.0)
    connection = MagicMock(in_transaction=False)
    operations = []

    def first_batch(_connection):
        operations.append("journal")
        clock.now = SHARED_TICK_SECONDS + BOUNDED_UNIT_SECONDS
        return 1

    with tempfile.TemporaryDirectory() as directory, \
            patch.object(lane_queue, "time", SimpleNamespace(monotonic=lambda: clock.now)), \
            patch.object(lane_queue.config, "db_path", return_value=Path(directory)), \
            patch.object(lane_queue.config, "open_ledger_maintenance_connection", return_value=connection), \
            patch("spendguard.store.money_ledger.drain_retired_rollup_journal_batch", side_effect=first_batch), \
            patch("spendguard.store.call_corpus.migrate_retained_content_batch") as content, \
            patch("spendguard.store.call_corpus.backfill_call_io_metadata_batch") as metadata, \
            patch.object(lane_queue, "record_background_maintenance_outcome") as record:
        lane_queue.maintain_retired_ledger_storage(deadline_at=SHARED_TICK_SECONDS)
    assert operations == ["journal"]
    content.assert_not_called()
    metadata.assert_not_called()
    outcomes = {call.args[0]: call.args[1] for call in record.call_args_list}
    assert outcomes["retained_call_content"]["status"] == "deferred"
    assert outcomes["call_io_metadata"]["status"] == "deferred"
    assert clock.now <= SHARED_TICK_SECONDS + BOUNDED_UNIT_SECONDS





def test_snapshot_verification_does_not_hold_drain_lock():
    import threading
    entered = threading.Event()
    finish = threading.Event()
    errors = []

    def verify():
        entered.set()
        assert finish.wait(timeout=scaled_test_hang_guard_seconds())
        return {"status": "complete"}

    def maintain():
        try:
            lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
        except Exception as error:
            errors.append(error)

    with tempfile.TemporaryDirectory() as directory, \
            patch.object(lane_queue.config, "HOME", Path(directory)), \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch("spendguard.manage.admission.retain_verified_full_snapshots", side_effect=lambda **_: verify()):
        thread = threading.Thread(target=maintain)
        thread.start()
        try:
            assert entered.wait(timeout=scaled_test_hang_guard_seconds())
            drain_lock = lane_queue._acquire_drain_lock()
            try:
                assert drain_lock is not None and drain_lock >= 0
            finally:
                lane_queue._release_drain_lock(drain_lock)
            competing = lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
            assert not competing
            latest = lane_queue.read_background_maintenance_status()["latest"]
            assert "full_snapshot_retention" not in latest
        finally:
            finish.set()
            thread.join(timeout=scaled_test_hang_guard_seconds())
        assert not thread.is_alive()
        assert not errors


def test_snapshot_deferral_streak_is_persisted_and_reset():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
        for _ in range(2):
            lane_queue.record_background_maintenance_outcome(
                "full_snapshot_retention", {"status": "deferred"}, 0)
        result = lane_queue.read_background_maintenance_status()["latest"]["full_snapshot_retention"]["result"]
        assert result["deferral_count"] == 2
        assert result["deferral_started_at"]
        lane_queue.record_background_maintenance_outcome(
            "full_snapshot_retention", {"status": "complete"}, 0)
        lane_queue.record_background_maintenance_outcome(
            "full_snapshot_retention", {"status": "deferred"}, 0)
        result = lane_queue.read_background_maintenance_status()["latest"]["full_snapshot_retention"]["result"]
        assert result["deferral_count"] == 1


def test_snapshot_lock_unavailable_is_a_maintenance_error():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "_acquire_queue_file_lock", return_value=-1), \
            patch.object(lane_queue, "run_recorded_background_maintenance"), \
            patch.object(lane_queue, "maintain_ledger_space_report"):
        try:
            lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
        except RuntimeError as error:
            assert str(error) == "snapshot retention writer lock unavailable"
        else:
            raise AssertionError("lock failure must propagate")


if __name__ == "__main__":
    test_interrupted_snapshot_is_recorded_as_deferral_and_cli_succeeds()
    test_queue_defers_all_steps_after_the_first_unit_spends_deadline()
    test_archive_batches_receive_the_shared_tick_deadline()
    test_scheduled_reclaim_receives_shared_tick_deadline()
    test_snapshot_verification_uses_tick_deadline_and_its_own_budget()
    test_ledger_maintenance_stops_between_batches_at_shared_deadline()
    test_snapshot_verification_does_not_hold_drain_lock()
    test_snapshot_deferral_streak_is_persisted_and_reset()
    test_snapshot_lock_unavailable_is_a_maintenance_error()


def test_queue_maintenance_errors_name_the_step_and_retain_traceback():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "maintain_ledger_space_report", side_effect=sqlite3.OperationalError("disk failure")), \
            patch.object(lane_queue, "run_recorded_background_maintenance", return_value={}), \
            patch.object(lane_queue, "_acquire_queue_file_lock", return_value=None):
        errors = lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
        latest = lane_queue.read_background_maintenance_status()["latest"]
    assert errors[0]["step"] == "ledger_space"
    assert errors[0]["class"] == "OperationalError"
    assert "disk failure" in errors[0]["traceback"]
    assert latest["ledger_space"]["error"]["traceback"] == errors[0]["traceback"]


def test_queue_only_defers_interrupt_marked_by_its_deadline_handler():
    deadline_error = sqlite3.OperationalError("interrupted")
    deadline_error.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
    deadline_error.maintenance_deadline_interrupted = True
    deadline_error.maintenance_deadline_at = float("inf")
    other_error = sqlite3.OperationalError("interrupted")
    other_error.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
    wrong_deadline_error = sqlite3.OperationalError("interrupted")
    wrong_deadline_error.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
    wrong_deadline_error.maintenance_deadline_interrupted = True
    wrong_deadline_error.maintenance_deadline_at = 0
    busy_error = sqlite3.OperationalError("database is locked")
    busy_error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    locked_error = sqlite3.OperationalError("database table is locked")
    locked_error.sqlite_errorcode = sqlite3.SQLITE_LOCKED
    for failure, deferred in ((deadline_error, True), (other_error, False),
                              (wrong_deadline_error, False), (busy_error, False), (locked_error, False)):
        with tempfile.TemporaryDirectory() as directory, \
                patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
                patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
                patch.object(lane_queue, "_release_drain_lock"), \
                patch.object(lane_queue, "maintain_ledger_space_report", side_effect=failure), \
                patch.object(lane_queue, "run_recorded_background_maintenance", return_value={}), \
                patch.object(lane_queue, "_acquire_queue_file_lock", return_value=None):
            errors = lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
            latest = lane_queue.read_background_maintenance_status()["latest"]
        if deferred:
            assert not errors
            assert latest["ledger_space"]["result"]["status"] == "deferred"
            assert latest["ledger_space"]["error"] is None
        else:
            assert errors[0]["step"] == "ledger_space"


if __name__ == "__main__":
    test_queue_maintenance_errors_name_the_step_and_retain_traceback()
    test_queue_only_defers_interrupt_marked_by_its_deadline_handler()


def test_rollup_progress_handler_marks_only_its_own_sqlite_interrupt():
    from spendguard.store.money_ledger.ledger_push_rollup import deadline_guarded_rollup_sql

    with sqlite3.connect(":memory:") as connection:
        try:
            with deadline_guarded_rollup_sql(connection, time.monotonic() - SHARED_TICK_SECONDS, 1):
                connection.execute("SELECT 1").fetchone()
        except sqlite3.OperationalError as failure:
            assert failure.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
            assert failure.maintenance_deadline_interrupted
        else:
            raise AssertionError("SQLite progress handler must interrupt the query")
        try:
            with deadline_guarded_rollup_sql(connection, float("inf"), 1):
                connection.execute("SELECT * FROM missing_table").fetchone()
        except sqlite3.OperationalError as failure:
            assert not getattr(failure, "maintenance_deadline_interrupted", False)
        else:
            raise AssertionError("SQL error must propagate")


if __name__ == "__main__":
    test_rollup_progress_handler_marks_only_its_own_sqlite_interrupt()


def test_rollup_frontier_does_not_hide_unrelated_sqlite_error_after_deadline():
    from spendguard.store.money_ledger import ledger_daily_rollup
    failure = sqlite3.OperationalError("disk I/O error")
    context = SimpleNamespace(_daily_rollup_settings=SimpleNamespace(
        open_ledger_maintenance_connection=lambda *_args, **_kwargs: sqlite3.connect(":memory:")))
    with patch.object(ledger_daily_rollup, "first_closed_day_projection_frontier", side_effect=failure):
        try:
            ledger_daily_rollup.capture_closed_day_frontier(
                context, "unused", "unused", time.monotonic() - SHARED_TICK_SECONDS, (), {}, 1)
        except sqlite3.OperationalError as caught:
            assert caught is failure
        else:
            raise AssertionError("an unrelated SQLite error must not become a deadline deferral")


if __name__ == "__main__":
    test_rollup_frontier_does_not_hide_unrelated_sqlite_error_after_deadline()
