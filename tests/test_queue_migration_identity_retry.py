"""A failed source drop cannot duplicate or silently lose migrated queue work."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-queue-migration-retry-")

import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.store.money_ledger import ledger_writer

MIGRATION_TEST_INTENT = "migration-retry"
MIGRATION_TEST_TASKS = ("first", "second")
MIGRATION_TEST_STATES = ("pending", "gate_blocked")
MIGRATION_LATE_TASK = "late"


def test_queue_migration_retry_keeps_one_copy_per_source_row():
    with tempfile.TemporaryDirectory(dir=lane_queue.config.HOME) as directory:
        source = Path(directory) / "source.sqlite"
        destination = Path(directory) / "destination.sqlite"
        with sqlite3.connect(source) as connection:
            lane_queue._ensure_queue_schema(connection)
            connection.executemany(
                "INSERT INTO lane_queue(intent,task,state) VALUES(?,?,?)",
                [(MIGRATION_TEST_INTENT, task, state) for task, state in zip(MIGRATION_TEST_TASKS, MIGRATION_TEST_STATES)],
            )
        original_write = ledger_writer.run_ledger_write
        failed = []

        def fail_source_drop_once(callback, *args, **kwargs):
            if callback.__name__ == "drop_migrated_ledger_queue_table" and not failed:
                failed.append(True)
                raise RuntimeError("injected source drop failure")
            return original_write(callback, *args, **kwargs)

        with patch.object(lane_queue.config, "db_path", return_value=source), \
             patch.object(lane_queue.config, "lane_queue_db_path", return_value=destination):
            with patch.object(ledger_writer, "run_ledger_write", side_effect=fail_source_drop_once):
                first = lane_queue.migrate_from_ledger()
            assert first.get("error") and not first["dropped"], first
            with sqlite3.connect(destination) as connection:
                copied_before_retry = connection.execute("SELECT task FROM lane_queue ORDER BY task").fetchall()
            assert copied_before_retry == [(task,) for task in MIGRATION_TEST_TASKS], copied_before_retry
            second = lane_queue.migrate_from_ledger()
            assert second["dropped"], second
            with sqlite3.connect(destination) as connection:
                rows = connection.execute("SELECT task,state FROM lane_queue ORDER BY task").fetchall()
            assert rows == list(zip(MIGRATION_TEST_TASKS, MIGRATION_TEST_STATES)), rows


def test_queue_migration_refuses_a_source_change_before_drop():
    with tempfile.TemporaryDirectory(dir=lane_queue.config.HOME) as directory:
        source = Path(directory) / "source.sqlite"
        destination = Path(directory) / "destination.sqlite"
        with sqlite3.connect(source) as connection:
            lane_queue._ensure_queue_schema(connection)
            connection.execute("INSERT INTO lane_queue(intent,task,state) VALUES(?,?,?)",
                               (MIGRATION_TEST_INTENT, MIGRATION_TEST_TASKS[0], MIGRATION_TEST_STATES[0]))
        original_write = ledger_writer.run_ledger_write
        injected = []

        def add_source_row_before_drop(callback, *args, **kwargs):
            if callback.__name__ == "drop_migrated_ledger_queue_table" and not injected:
                injected.append(True)
                with sqlite3.connect(source) as connection:
                    connection.execute("INSERT INTO lane_queue(intent,task,state) VALUES(?,?,?)",
                                       (MIGRATION_TEST_INTENT, MIGRATION_LATE_TASK, MIGRATION_TEST_STATES[0]))
            return original_write(callback, *args, **kwargs)

        with patch.object(lane_queue.config, "db_path", return_value=source), \
             patch.object(lane_queue.config, "lane_queue_db_path", return_value=destination):
            with patch.object(ledger_writer, "run_ledger_write", side_effect=add_source_row_before_drop):
                first = lane_queue.migrate_from_ledger()
            assert first.get("error") and not first["dropped"], first
            with sqlite3.connect(source) as connection:
                assert connection.execute("SELECT COUNT(*) FROM lane_queue").fetchone()[0] == len(MIGRATION_TEST_TASKS)
            second = lane_queue.migrate_from_ledger()
            assert second["dropped"], second
            with sqlite3.connect(destination) as connection:
                tasks = connection.execute("SELECT task FROM lane_queue ORDER BY id").fetchall()
            assert tasks == [(MIGRATION_TEST_TASKS[0],), (MIGRATION_LATE_TASK,)], tasks


if __name__ == "__main__":
    test_queue_migration_refuses_a_source_change_before_drop()
    test_queue_migration_retry_keeps_one_copy_per_source_row()
    print("queue migration identity retry: PASS")
