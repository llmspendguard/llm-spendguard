"""Projection SQL must return the admitted writer's connection settings intact."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import contextlib
import pathlib
import sqlite3
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.store.configuration import config
from spendguard.store.money_ledger import ledger_push_rollup as push, ledger_writer, ledger_writer_accessors


ROLLUP_SETTINGS_DATABASE_NAME = "projection.sqlite"
ROLLUP_SETTINGS_BOUNDARY = "2000-01-02"
ROLLUP_SETTINGS_PROGRESS_STEPS = config.LEDGER_QUERY_PROGRESS_VM_INSTRUCTIONS


def projection_settings_context(database):
    return SimpleNamespace(db_path=database, _daily_rollup_money_columns={},
                           _daily_rollup_settings=config)


def projection_settings_deadline():
    return time.monotonic() + config.LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S


def test_projection_restores_outer_progress_handler_and_busy_timeout():
    with tempfile.TemporaryDirectory() as directory:
        database = pathlib.Path(directory) / ROLLUP_SETTINGS_DATABASE_NAME
        context = projection_settings_context(database)

        def sentinel():
            return 0

        def install_outer_settings():
            connection = ledger_writer.current_ledger_writer_connection(database)
            connection.set_progress_handler(sentinel, ROLLUP_SETTINGS_PROGRESS_STEPS)
            return connection.execute("PRAGMA busy_timeout").fetchone()[0]

        original_timeout = ledger_writer.run_ledger_write(install_outer_settings, database)
        try:
            assert push.maintain_daily_projection(
                context, ROLLUP_SETTINGS_BOUNDARY, projection_settings_deadline(), 0,
                lambda connection, money: None, None, "unused_state", "unused_dirty") is False

            def inspect_restored_settings():
                connection = ledger_writer.current_ledger_writer_connection(database)
                return connection._ledger_progress, connection.execute("PRAGMA busy_timeout").fetchone()[0]

            progress, timeout = ledger_writer.run_ledger_write(inspect_restored_settings, database)
            assert progress == (sentinel, ROLLUP_SETTINGS_PROGRESS_STEPS)
            assert timeout == original_timeout
        finally:
            ledger_writer.run_ledger_write(
                lambda: ledger_writer.current_ledger_writer_connection(database).set_progress_handler(None, 0), database)


def test_projection_busy_lock_fails_with_scoped_timeout_and_restores_settings():
    with tempfile.TemporaryDirectory() as directory:
        database = pathlib.Path(directory) / ROLLUP_SETTINGS_DATABASE_NAME
        context = projection_settings_context(database)
        original_timeout = ledger_writer.run_ledger_write(
            lambda: ledger_writer.current_ledger_writer_connection(database).execute(
                "PRAGMA busy_timeout").fetchone()[0], database)
        expected_timeout = int(config.SPEND_DAILY_ROLLUP_WRITE_TIMEOUT_S * config.LEDGER_TIMEOUT_MS_PER_S)
        original_write_scope = ledger_writer_accessors.enter_isolated_nested_ledger_write
        observed_timeouts = []

        @contextlib.contextmanager
        def inspect_projection_timeout(connection, **kwargs):
            observed_timeouts.append(kwargs["sqlite_busy_timeout_ms"])
            with original_write_scope(connection, **kwargs):
                yield

        with sqlite3.connect(database) as lock_connection:
            lock_connection.execute("BEGIN IMMEDIATE")
            with patch.object(ledger_writer_accessors, "enter_isolated_nested_ledger_write", inspect_projection_timeout):
                try:
                    push.maintain_daily_projection(
                        context, ROLLUP_SETTINGS_BOUNDARY, projection_settings_deadline(), 0,
                        lambda connection, money: None, None, "unused_state", "unused_dirty")
                except sqlite3.OperationalError as failure:
                    assert failure.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                else:
                    raise AssertionError("a held SQLite writer lock must stop this projection unit")
        assert observed_timeouts == [expected_timeout]

        restored_timeout = ledger_writer.run_ledger_write(
            lambda: ledger_writer.current_ledger_writer_connection(database).execute(
                "PRAGMA busy_timeout").fetchone()[0], database)
        assert restored_timeout == original_timeout


if __name__ == "__main__":
    test_projection_restores_outer_progress_handler_and_busy_timeout()
    test_projection_busy_lock_fails_with_scoped_timeout_and_restores_settings()
