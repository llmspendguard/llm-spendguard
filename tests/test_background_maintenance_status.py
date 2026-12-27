"""Background maintenance reports bounded durable success and failure history."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import tempfile
import ast
import inspect
import sqlite3
import threading
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
from concurrent.futures import ThreadPoolExecutor

from _private_module_time import private_module_time
from _runner_budget_calibration import effective_runner_budget_scale

from spendguard.manage.token_operations import lane_queue

DEFERRAL_TEST_BUDGET_SECONDS = 0.05
MAINTENANCE_WRITER_GUARD_SECONDS = 30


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
    with patch.object(lane_queue, "time", private_module_time(
            lane_queue, monotonic=Mock(side_effect=lambda: next(clock)))):
        result = lane_queue.run_maintenance_batches(lambda: calls.append(1) or 10, 1.0)
    assert len(calls) == 3
    assert result["moved"] == 30
    assert result["rows_per_second"] > 0



def test_maintenance_yields_after_writer_contention():
    with tempfile.TemporaryDirectory() as directory:
        path = str(Path(directory) / "contention.sqlite")
        with sqlite3.connect(path) as writer, sqlite3.connect(path, isolation_level=None) as maintenance:
            writer.execute("CREATE TABLE items (value INTEGER)")
            writer.execute("INSERT INTO items VALUES (1)")
            budget_seconds = 0.05
            clock = iter((0.0, 0.0, 0.0, budget_seconds, budget_seconds))
            with patch.object(lane_queue, "time", private_module_time(
                    lane_queue, monotonic=Mock(side_effect=lambda: next(clock)))):
                result = lane_queue.run_maintenance_batches(
                    lambda: maintenance.execute("INSERT INTO items VALUES (2)").rowcount,
                    budget_seconds, connection=maintenance)
            assert maintenance.execute("PRAGMA busy_timeout").fetchone()[0] == int(
                budget_seconds * lane_queue.QUEUE_MILLISECONDS_PER_SECOND)
            assert result["status"] == "lock_contention"
            assert result["moved"] == 0
            writer.rollback()
            assert maintenance.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0


def test_maintenance_retries_immediate_locked_error():
    error = sqlite3.OperationalError("locked")
    error.sqlite_errorcode = sqlite3.SQLITE_LOCKED
    connection = MagicMock(in_transaction=False)
    operation = MagicMock(side_effect=[error, 1, 0])
    with patch.object(lane_queue, "time", private_module_time(
            lane_queue, monotonic=Mock(return_value=0.0), sleep=Mock())):
        result = lane_queue.run_maintenance_batches(operation, 1.0, connection=connection)
    assert result["moved"] == 1
    assert result["remaining"] == 0
    assert operation.call_count == 3



def test_maintenance_waits_for_concurrent_writer_then_succeeds():
    """A batch blocked by a writer completes after that writer releases its lock."""
    with tempfile.TemporaryDirectory() as directory:
        path = str(Path(directory) / "writer.sqlite")
        with sqlite3.connect(path) as setup:
            setup.execute("CREATE TABLE items (value INTEGER)")
        writer_holds_lock = threading.Event()
        release_writer = threading.Event()
        lock_contention_seen = threading.Event()
        def hold_writer_transaction():
            with sqlite3.connect(path) as writer:
                writer.execute("INSERT INTO items VALUES (1)")
                writer_holds_lock.set()
                release_writer.wait()
        writer_thread = threading.Thread(target=hold_writer_transaction)
        writer_thread.start()
        guard_seconds = MAINTENANCE_WRITER_GUARD_SECONDS * effective_runner_budget_scale()
        try:
            assert writer_holds_lock.wait(guard_seconds), "writer did not acquire its transaction lock"

            def run_contending_maintenance():
                with sqlite3.connect(path, isolation_level=None, timeout=0) as maintenance:
                    inserted = [False]

                    class ImmediateContentionConnection:
                        @property
                        def in_transaction(self):
                            return maintenance.in_transaction

                        def execute(self, statement):
                            if statement.startswith("PRAGMA busy_timeout="):
                                return maintenance.execute("PRAGMA busy_timeout=0")
                            return maintenance.execute(statement)

                        def rollback(self):
                            return maintenance.rollback()

                    def insert_after_writer():
                        if not inserted[0]:
                            try:
                                count = maintenance.execute("INSERT INTO items VALUES (2)").rowcount
                            except sqlite3.OperationalError as error:
                                if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                                    lock_contention_seen.set()
                                raise
                            inserted[0] = True
                            return count
                        return 0

                    with patch.object(lane_queue, "time", private_module_time(
                            lane_queue, monotonic=Mock(return_value=0.0))):
                        result = lane_queue.run_maintenance_batches(
                            insert_after_writer, guard_seconds, connection=ImmediateContentionConnection())
                return result

            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    completed = pool.submit(run_contending_maintenance)
                    assert lock_contention_seen.wait(guard_seconds), "maintenance never met the writer's lock"
                    assert writer_holds_lock.is_set() and not release_writer.is_set()
                    release_writer.set()
                    try:
                        result = completed.result(timeout=guard_seconds)
                    except TimeoutError as error:
                        if completed.done():
                            raise
                        raise AssertionError("maintenance did not finish after writer release") from error
                    assert result["moved"] == 1
                    assert result["remaining"] == 0
                finally:
                    release_writer.set()
            with sqlite3.connect(path) as verification:
                assert verification.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 2
        finally:
            release_writer.set()
            writer_thread.join(guard_seconds)
            assert not writer_thread.is_alive(), "writer did not finish after release"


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
        assert connection.execute.call_args_list[-1].args == ("PRAGMA wal_checkpoint(PASSIVE)",)
        connection.close.assert_called_once_with()



def test_ledger_failure_does_not_skip_later_maintenance():
    from spendguard.store import call_corpus, money_ledger

    with tempfile.TemporaryDirectory() as directory:
        ledger_path = Path(directory) / "ledger.sqlite"
        ledger_path.touch()
        connection = MagicMock(in_transaction=True)
        with patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
                patch.object(lane_queue.config, "db_path", return_value=ledger_path), \
                patch.object(lane_queue.config, "open_ledger_maintenance_connection", return_value=connection), \
                patch.object(money_ledger, "drain_retired_rollup_journal_batch", return_value=0), \
                patch.object(call_corpus, "migrate_retained_content_batch", side_effect=RuntimeError("content failure")), \
                patch.object(call_corpus, "backfill_call_io_metadata_batch", return_value=0) as backfill:
            try:
                lane_queue.maintain_retired_ledger_storage()
            except RuntimeError as error:
                assert str(error) == "content failure"
            else:
                raise AssertionError("maintenance failure was hidden")
            status = lane_queue.read_background_maintenance_status()["latest"]
        backfill.assert_called_once_with(connection)
        connection.rollback.assert_called_once_with()
        assert status["retained_call_content"]["error"]["message"] == "content failure"
        assert status["call_io_metadata"]["error"] is None


def test_ledger_failed_transaction_is_rolled_back_before_next_step():
    from spendguard.store import call_corpus, money_ledger

    with tempfile.TemporaryDirectory() as directory:
        ledger_path = Path(directory) / "ledger.sqlite"
        connection = sqlite3.connect(ledger_path, isolation_level=None)
        connection.execute("CREATE TABLE items (value INTEGER)")

        def fail_with_open_transaction(_connection):
            _connection.execute("BEGIN IMMEDIATE")
            _connection.execute("INSERT INTO items VALUES (1)")
            raise RuntimeError("interrupted migration")

        def next_step(_connection):
            _connection.execute("BEGIN IMMEDIATE")
            _connection.execute("INSERT INTO items VALUES (2)")
            _connection.commit()
            return 0

        with patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
                patch.object(lane_queue.config, "db_path", return_value=ledger_path), \
                patch.object(lane_queue.config, "open_ledger_maintenance_connection", return_value=connection), \
                patch.object(money_ledger, "drain_retired_rollup_journal_batch", return_value=0), \
                patch.object(call_corpus, "migrate_retained_content_batch", side_effect=fail_with_open_transaction), \
                patch.object(call_corpus, "backfill_call_io_metadata_batch", side_effect=next_step):
            try:
                lane_queue.maintain_retired_ledger_storage()
            except RuntimeError as error:
                assert str(error) == "interrupted migration"
            else:
                raise AssertionError("maintenance failure was hidden")
        with sqlite3.connect(ledger_path) as verification:
            assert verification.execute("SELECT value FROM items").fetchall() == [(2,)]


def test_archive_failure_preserves_previous_cursor():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
        name = "queue_archive_index_backfill"
        cursor = 42
        lane_queue.record_background_maintenance_outcome(name, {"cursor": cursor}, 0)
        calls = iter(({"cursor": None, "complete": False}, RuntimeError("index interrupted")))
        def fail_archive_unit():
            result = next(calls)
            if isinstance(result, Exception):
                raise result
            return result
        try:
            lane_queue.run_archive_index_maintenance_batches(fail_archive_unit, status_name=name)
        except RuntimeError as error:
            assert error.archive_maintenance_progress["cursor"] == cursor
        else:
            raise AssertionError("archive failure was hidden")


def test_maintenance_requires_existing_queue_lock():
    with patch.object(lane_queue, "_acquire_drain_lock", return_value=None), \
            patch.object(lane_queue, "maintain_retired_ledger_storage") as maintenance:
        assert lane_queue.run_queue_background_maintenance() == []
        maintenance.assert_not_called()


def test_tick_persists_maintenance_entry_failures():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch.object(lane_queue, "queue_management_plan", return_value={"ready_pending": 0}), \
            patch.object(lane_queue, "_overloaded", return_value=False), \
            patch.object(lane_queue, "reclaim_expired_leases", return_value={}), \
            patch.object(lane_queue, "purge", return_value={}), \
            patch.object(lane_queue, "queue_depth", return_value={}):
        with patch.object(lane_queue, "_acquire_drain_lock", side_effect=OSError("lock failed")):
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
        assert outcome["error"] == errors[0]
        assert errors[0]["step"] == "ledger"
        assert errors[0]["class"] == "ValueError" and errors[0]["message"] == "step failed"
        assert "ValueError: step failed" in errors[0]["traceback"]
        assert outcome["timestamp"]
        assert latest["queue_maintenance"]["error"] == errors[0]
        assert latest["queue_maintenance"]["timestamp"]


def test_archive_maintenance_passes_its_budget_deadline():
    deadlines = []
    with patch.object(lane_queue, "read_background_maintenance_status", return_value={"latest": {}}):
        before = lane_queue.time.monotonic()
        lane_queue.run_archive_index_maintenance_batches(
            lambda deadline: deadlines.append(deadline) or {"complete": True},
            budget_seconds=1, pass_deadline=True)
        after = lane_queue.time.monotonic()
    assert len(deadlines) == 1
    assert before + 1 <= deadlines[0] <= after + 1


def test_archive_maintenance_records_budget_deferral_once():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
        operation = MagicMock(return_value={"complete": False, "deferred": "insufficient budget"})
        with patch.object(lane_queue, "time", private_module_time(
                lane_queue, monotonic=Mock(return_value=0.0))):
            result = lane_queue.run_archive_index_maintenance_batches(
                operation, budget_seconds=DEFERRAL_TEST_BUDGET_SECONDS, status_name="fixture")
        lane_queue.record_background_maintenance_outcome("fixture", result, 0)
        saved = lane_queue.read_background_maintenance_status()["latest"]["fixture"]["result"]
        assert saved["deferred"] == "insufficient budget"
        assert saved["units_done"] == 0
        operation.assert_called_once()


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
    test_maintenance_yields_after_writer_contention()
    test_maintenance_retries_immediate_locked_error()
    test_maintenance_waits_for_concurrent_writer_then_succeeds()
    test_ledger_maintenance_records_bounded_metadata_backfill()
    test_ledger_failure_does_not_skip_later_maintenance()
    test_ledger_failed_transaction_is_rolled_back_before_next_step()
    test_archive_failure_preserves_previous_cursor()
    test_maintenance_requires_existing_queue_lock()
    test_tick_persists_maintenance_entry_failures()
    test_maintenance_step_failure_is_persisted()
    test_archive_maintenance_passes_its_budget_deadline()
    test_archive_maintenance_records_budget_deferral_once()
    test_queue_tick_can_skip_background_maintenance()
    test_fleet_installation_disables_background_maintenance()
