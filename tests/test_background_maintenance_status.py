"""Background maintenance reports bounded durable success and failure history."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import tempfile
import ast
import inspect
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch

from spendguard.manage.token_operations import lane_queue


def check_background_maintenance_status():
    with tempfile.TemporaryDirectory() as directory:
        with patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
            lane_queue.record_background_maintenance_outcome("fixture", {"moved": 3}, 0.25)
            lane_queue.record_background_maintenance_outcome("fixture", None, 0.5, RuntimeError("failure"))
            status = lane_queue.read_background_maintenance_status()
            assert status["latest"]["fixture"]["error"] == {"class": "RuntimeError", "message": "failure"}
            assert status["history"][-2]["result"]["moved"] == 3
            assert status["history"][-1]["duration_seconds"] == 0.5
            for _ in range(lane_queue.MAINTENANCE_HISTORY_LIMIT + 1):
                lane_queue.record_background_maintenance_outcome("fixture", {}, 0)
            assert len(lane_queue.read_background_maintenance_status()["history"]) == lane_queue.MAINTENANCE_HISTORY_LIMIT
    print("[OK] background maintenance status records bounded history and failures")


def test_maintenance_batches_stop_at_deadline():
    clock = iter((0.0, 0.0, 0.4, 0.8, 1.2, 1.2))
    calls = []
    with patch.object(lane_queue.time, "monotonic", side_effect=lambda: next(clock)):
        result = lane_queue.run_maintenance_batches(lambda: calls.append(1) or 10, 1.0)
    assert len(calls) == 3
    assert result["moved"] == 30
    assert result["rows_per_second"] > 0


def test_ledger_maintenance_records_bounded_metadata_backfill():
    from spendguard.store import call_corpus, money_ledger

    moved_rows = 2
    with tempfile.TemporaryDirectory() as directory:
        ledger_path = Path(directory) / "ledger.sqlite"
        ledger_path.touch()
        connection = MagicMock()
        with patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
                patch.object(lane_queue.config, "db_path", return_value=ledger_path), \
                patch.object(lane_queue.config, "open_ledger_maintenance_connection", return_value=connection), \
                patch.object(money_ledger, "drain_retired_rollup_journal_batch", return_value=0), \
                patch.object(call_corpus, "migrate_retained_content_batch", return_value=0), \
                patch.object(call_corpus, "backfill_call_io_metadata_batch", side_effect=[moved_rows, 0]) as backfill:
            result = lane_queue.maintain_retired_ledger_storage()
            status = lane_queue.read_background_maintenance_status()["latest"]
        assert result["call_io_metadata_rows"] == moved_rows
        assert status["call_io_metadata"]["result"]["moved"] == moved_rows
        assert status["call_io_metadata"]["result"]["remaining"] == 0
        assert backfill.call_count == 2
        connection.execute.assert_called_once_with("PRAGMA wal_checkpoint(PASSIVE)")
        connection.close.assert_called_once_with()


def test_maintenance_requires_existing_queue_lock():
    with patch.object(lane_queue, "_acquire_drain_lock", return_value=None), \
            patch.object(lane_queue, "maintain_retired_ledger_storage") as maintenance:
        try:
            lane_queue.run_queue_background_maintenance()
        except RuntimeError as error:
            assert "lock unavailable" in str(error)
        else:
            raise AssertionError("maintenance ran without the queue lock")
        maintenance.assert_not_called()


def test_tick_persists_maintenance_entry_failures():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch.object(lane_queue, "queue_management_plan", return_value={"ready_pending": 0}), \
            patch.object(lane_queue, "_overloaded", return_value=False), \
            patch.object(lane_queue, "reclaim_expired_leases", return_value={}), \
            patch.object(lane_queue, "purge", return_value={}), \
            patch.object(lane_queue, "queue_depth", return_value={}):
        for failure in (None, OSError("lock failed")):
            with patch.object(lane_queue, "_acquire_drain_lock", side_effect=([failure] if failure is None else failure)):
                report = lane_queue.manage_queue_tick(execute=True, process=False, background_maintenance=True)
            outcome = lane_queue.read_background_maintenance_status()["latest"]["queue_maintenance"]
            assert outcome["error"] == report["maintenance_errors"][0]
            assert outcome["timestamp"]


def test_maintenance_step_failure_is_persisted():
    from spendguard.manage import admission

    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "maintain_retired_ledger_storage", side_effect=ValueError("step failed")), \
            patch("spendguard.platform.run_scheduled_home_reclaim", return_value={}), \
            patch.object(admission, "retain_verified_full_snapshots", return_value={}), \
            patch.object(lane_queue, "queue_management_plan", return_value={"ready_pending": 0}), \
            patch.object(lane_queue, "_overloaded", return_value=False), \
            patch.object(lane_queue, "reclaim_expired_leases", return_value={}), \
            patch.object(lane_queue, "purge", return_value={}), \
            patch.object(lane_queue, "queue_depth", return_value={}):
        errors = lane_queue.manage_queue_tick(execute=True, process=False, background_maintenance=True)["maintenance_errors"]
        latest = lane_queue.read_background_maintenance_status()["latest"]
        outcome = latest["ledger"]
        assert outcome["error"] == errors[0] == {"class": "ValueError", "message": "step failed"}
        assert outcome["timestamp"]
        assert latest["queue_maintenance"]["error"] == errors[0]
        assert latest["queue_maintenance"]["timestamp"]


def test_queue_tick_can_skip_background_maintenance():
    plan = {"ready_pending": 0}
    with patch.object(lane_queue, "queue_management_plan", return_value=plan), \
            patch.object(lane_queue, "_overloaded", return_value=False), \
            patch.object(lane_queue, "run_queue_background_maintenance") as maintenance, \
            patch.object(lane_queue, "reclaim_expired_leases", return_value={}), \
            patch.object(lane_queue, "purge", return_value={}), \
            patch.object(lane_queue, "queue_depth", return_value={}):
        lane_queue.manage_queue_tick(execute=True, process=False, background_maintenance=False)
        maintenance.assert_not_called()


def test_fleet_installation_disables_background_maintenance():
    from spendguard.platform import fleet
    tree = ast.parse(textwrap.dedent(inspect.getsource(fleet.install_periodic_launchd_fleet_jobs)))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "manage_queue_tick"]
    assert len(calls) == 1
    assert all(keyword.arg != "background_maintenance" or
               (isinstance(keyword.value, ast.Constant) and keyword.value.value is False)
               for keyword in calls[0].keywords)
    assert inspect.signature(lane_queue.manage_queue_tick).parameters["background_maintenance"].default is False


if __name__ == "__main__":
    check_background_maintenance_status()
    test_maintenance_batches_stop_at_deadline()
    test_ledger_maintenance_records_bounded_metadata_backfill()
    test_maintenance_requires_existing_queue_lock()
    test_tick_persists_maintenance_entry_failures()
    test_maintenance_step_failure_is_persisted()
    test_queue_tick_can_skip_background_maintenance()
    test_fleet_installation_disables_background_maintenance()
