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
from spendguard.store.money_ledger import (ledger_push_rollup as push, ledger_project_est_rollup as project_est,
                                           ledger_project_spend_rollup as project_spend,
                                           ledger_receipt_est_rollup as receipt_est,
                                           ledger_receipt_settlement_rollup as settlement,
                                           ledger_writer, ledger_writer_accessors)


ROLLUP_SETTINGS_DATABASE_NAME = "projection.sqlite"
ROLLUP_SETTINGS_BOUNDARY = "2000-01-02"
ROLLUP_SETTINGS_PROGRESS_STEPS = config.LEDGER_QUERY_PROGRESS_VM_INSTRUCTIONS


def projection_settings_context(database):
    return SimpleNamespace(db_path=database, _daily_rollup_money_columns={})


def projection_settings_entrypoints():
    return ((push, push.maintain_push_rollup, "_initialize_push_rollup"),
            (project_est, project_est.maintain_project_est_rollup, "_initialize_project_est_rollup"),
            (project_spend, project_spend.maintain_project_spend_rollup, "_initialize_project_spend_rollup"),
            (receipt_est, receipt_est.maintain_receipt_est_rollup, "_initialize_receipt_est_rollup"),
            (settlement, settlement.maintain_receipt_settlement_rollup,
             "_initialize_receipt_settlement_rollup"))


def projection_settings_deadline():
    return time.monotonic() + config.LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S


def test_projection_restores_outer_progress_handler_and_busy_timeout():
    for module, maintain, initializer in projection_settings_entrypoints():
        with tempfile.TemporaryDirectory() as directory:
            database = pathlib.Path(directory) / ROLLUP_SETTINGS_DATABASE_NAME
            context = projection_settings_context(database)

            def sentinel():
                return 0

            def install_outer_settings(database=database):
                connection = ledger_writer.current_ledger_writer_connection(database)
                connection.set_progress_handler(sentinel, ROLLUP_SETTINGS_PROGRESS_STEPS)
                return connection.execute("PRAGMA busy_timeout").fetchone()[0]

            original_timeout = ledger_writer.run_ledger_write(install_outer_settings, database)
            try:
                with patch.object(module, initializer, lambda connection, money: None):
                    assert maintain(context, ROLLUP_SETTINGS_BOUNDARY, projection_settings_deadline(), 0) is False

                def inspect_restored_settings(database=database):
                    connection = ledger_writer.current_ledger_writer_connection(database)
                    return connection._ledger_progress, connection.execute("PRAGMA busy_timeout").fetchone()[0]

                progress, timeout = ledger_writer.run_ledger_write(inspect_restored_settings, database)
                assert progress == (sentinel, ROLLUP_SETTINGS_PROGRESS_STEPS)
                assert timeout == original_timeout
            finally:
                ledger_writer.run_ledger_write(
                    lambda database=database: ledger_writer.current_ledger_writer_connection(database).set_progress_handler(None, 0),
                    database)


def test_projection_busy_lock_fails_with_scoped_timeout_and_restores_settings():
    for module, maintain, initializer in projection_settings_entrypoints():
        with tempfile.TemporaryDirectory() as directory:
            database = pathlib.Path(directory) / ROLLUP_SETTINGS_DATABASE_NAME
            context = projection_settings_context(database)

            def sentinel():
                return 0

            def install_outer_settings(database=database):
                connection = ledger_writer.current_ledger_writer_connection(database)
                connection.set_progress_handler(sentinel, ROLLUP_SETTINGS_PROGRESS_STEPS)
                return connection.execute("PRAGMA busy_timeout").fetchone()[0]

            original_timeout = ledger_writer.run_ledger_write(install_outer_settings, database)
            expected_timeout = int(config.SPEND_DAILY_ROLLUP_WRITE_TIMEOUT_S * config.LEDGER_TIMEOUT_MS_PER_S)
            original_write_scope = ledger_writer_accessors.enter_isolated_nested_ledger_write
            observed_timeouts = []

            @contextlib.contextmanager
            def inspect_projection_timeout(connection, observed_timeouts=observed_timeouts,
                                           original_write_scope=original_write_scope, **kwargs):
                observed_timeouts.append(kwargs["sqlite_busy_timeout_ms"])
                with original_write_scope(connection, **kwargs):
                    yield

            try:
                with sqlite3.connect(database) as lock_connection:
                    lock_connection.execute("BEGIN IMMEDIATE")
                    with patch.object(module, initializer, lambda connection, money: None), \
                            patch.object(ledger_writer_accessors, "enter_isolated_nested_ledger_write", inspect_projection_timeout):
                        try:
                            maintain(context, ROLLUP_SETTINGS_BOUNDARY, projection_settings_deadline(), 0)
                        except sqlite3.OperationalError as failure:
                            assert failure.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                        else:
                            raise AssertionError("a held SQLite writer lock must stop this projection unit")
                assert observed_timeouts == [expected_timeout]

                def inspect_restored_settings(database=database):
                    connection = ledger_writer.current_ledger_writer_connection(database)
                    return connection._ledger_progress, connection.execute("PRAGMA busy_timeout").fetchone()[0]

                progress, restored_timeout = ledger_writer.run_ledger_write(inspect_restored_settings, database)
                assert progress == (sentinel, ROLLUP_SETTINGS_PROGRESS_STEPS)
                assert restored_timeout == original_timeout
            finally:
                ledger_writer.run_ledger_write(
                    lambda database=database: ledger_writer.current_ledger_writer_connection(database).set_progress_handler(None, 0),
                    database)


if __name__ == "__main__":
    test_projection_restores_outer_progress_handler_and_busy_timeout()
    test_projection_busy_lock_fails_with_scoped_timeout_and_restores_settings()
