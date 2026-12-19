"""Writer failures resolve callers; bulk reservations preserve commit boundaries."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ledger-writer-failures-")
import concurrent.futures
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp())

from spendguard import config
from spendguard.store.money_ledger import ledger as ledger_module
from spendguard.store.money_ledger import ledger_writer as writer_module
from spendguard.ledger_writer import (
    close_ledger_writers, current_ledger_writer_connection,
    ledger_writer_bulk_transaction, run_ledger_write,
)

WRITER_FAILURE_TEST_WAIT_SECONDS = 10
WRITER_FAILURE_TEST_MESSAGE = "injected writer startup failure"
WRITER_FAILURE_TEST_TABLE = "CREATE TABLE writer_failure_probe(value INTEGER)"
WRITER_TEST_OPERATION_BUDGET_S = 0.3
WRITER_TEST_STARTUP_BUDGET_S = 3.0
WRITER_TEST_DELAY_S = 0.6
_original_test_schema_initializer = ledger_module.SpendLedger._initialize_spend_schema
_original_test_connection_open = config.open_ledger_connection


def delay_test_schema_initializer(ledger):
    time.sleep(WRITER_TEST_DELAY_S)
    return _original_test_schema_initializer(ledger)


def delay_test_writer_connection_open(*args, **kwargs):
    time.sleep(WRITER_TEST_DELAY_S)
    return _original_test_connection_open(*args, **kwargs)


def run_writer_failure_boundary_probe():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "writer.sqlite"
        with patch.object(config, "open_ledger_connection", side_effect=OSError(WRITER_FAILURE_TEST_MESSAGE)):
            with concurrent.futures.ThreadPoolExecutor() as executor:
                result = executor.submit(run_ledger_write, lambda: None, path)
                try:
                    result.result(timeout=WRITER_FAILURE_TEST_WAIT_SECONDS)
                except OSError as error:
                    assert str(error) == WRITER_FAILURE_TEST_MESSAGE
                else:
                    raise AssertionError("writer startup failure was swallowed")
        run_ledger_write(lambda: current_ledger_writer_connection().execute(WRITER_FAILURE_TEST_TABLE), path)
        def raise_writer_callback_timeout():
            raise TimeoutError(WRITER_FAILURE_TEST_MESSAGE)
        with concurrent.futures.ThreadPoolExecutor() as executor:
            callback_failure = executor.submit(run_ledger_write, raise_writer_callback_timeout, path)
            try:
                callback_failure.result(timeout=WRITER_FAILURE_TEST_WAIT_SECONDS)
            except TimeoutError as error:
                assert callback_failure.done(), "callback timeout was mistaken for an unresolved future"
                assert str(error) == WRITER_FAILURE_TEST_MESSAGE
            else:
                raise AssertionError("writer callback timeout was swallowed")
        try:
            with ledger_writer_bulk_transaction(path):
                run_ledger_write(lambda: current_ledger_writer_connection().execute(
                    "INSERT INTO writer_failure_probe VALUES (?)", (1,)), path)
                raise RuntimeError(WRITER_FAILURE_TEST_MESSAGE)
        except RuntimeError:
            pass
        assert run_ledger_write(lambda: current_ledger_writer_connection().execute(
            "SELECT COUNT(*) FROM writer_failure_probe").fetchone()[0], path) == 0
        entered = threading.Event()
        with concurrent.futures.ThreadPoolExecutor() as executor:
            with ledger_writer_bulk_transaction(path):
                def probe_reserved_writer_order():
                    entered.set()
                    return run_ledger_write(lambda: current_ledger_writer_connection().execute(
                        "SELECT COUNT(*) FROM writer_failure_probe").fetchone()[0], path)
                waiting = executor.submit(probe_reserved_writer_order)
                assert entered.wait(WRITER_FAILURE_TEST_WAIT_SECONDS)
                assert not waiting.done()
                run_ledger_write(lambda: current_ledger_writer_connection().execute(
                    "INSERT INTO writer_failure_probe VALUES (?)", (1,)), path)
            assert waiting.result(timeout=WRITER_FAILURE_TEST_WAIT_SECONDS) == 1
        close_ledger_writers()
    print("PASS: startup failure propagates; bulk rollback and concurrent admission preserve boundaries")


def test_schema_write_uses_startup_budget():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "schema.sqlite"
        with patch.object(config, "LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S", WRITER_TEST_OPERATION_BUDGET_S), \
             patch.object(config, "LEDGER_STARTUP_BUDGET_S", WRITER_TEST_STARTUP_BUDGET_S, create=True), \
             patch.object(ledger_module.SpendLedger, "_initialize_spend_schema", delay_test_schema_initializer):
            try:
                ledger = ledger_module.SpendLedger(path)
                assert ledger._cols
            finally:
                close_ledger_writers()


def test_schema_write_refuses_after_startup_budget():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "schema.sqlite"
        with patch.object(config, "LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S", WRITER_TEST_STARTUP_BUDGET_S), \
             patch.object(config, "LEDGER_STARTUP_BUDGET_S", WRITER_TEST_OPERATION_BUDGET_S, create=True), \
             patch.object(ledger_module.SpendLedger, "_initialize_spend_schema", delay_test_schema_initializer):
            try:
                try:
                    ledger_module.SpendLedger(path)
                except Exception as error:
                    from spendguard.store.spend_search.ledger_read_contracts import LedgerStartupDeadline
                    assert isinstance(error, LedgerStartupDeadline)
                else:
                    raise AssertionError("schema write exceeded startup budget without refusal")
            finally:
                close_ledger_writers()


def test_writer_startup_refuses_after_startup_budget():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "startup.sqlite"
        with patch.object(config, "LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S", WRITER_TEST_STARTUP_BUDGET_S), \
             patch.object(config, "LEDGER_STARTUP_BUDGET_S", WRITER_TEST_OPERATION_BUDGET_S, create=True), \
             patch.object(config, "open_ledger_connection", delay_test_writer_connection_open):
            try:
                try:
                    run_ledger_write(lambda: None, path)
                except Exception as error:
                    from spendguard.store.spend_search.ledger_read_contracts import LedgerStartupDeadline
                    assert isinstance(error, LedgerStartupDeadline)
                else:
                    raise AssertionError("writer startup exceeded its budget without refusal")
            finally:
                close_ledger_writers()


def test_schema_preserves_shorter_request_deadline():
    from spendguard.store.spend_search.ledger_read import ledger_request_scope
    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "schema-request-deadline.sqlite"
        with patch.object(config, "LEDGER_STARTUP_BUDGET_S", WRITER_TEST_STARTUP_BUDGET_S), \
             patch.object(ledger_module.SpendLedger, "_initialize_spend_schema", delay_test_schema_initializer):
            try:
                with ledger_request_scope(deadline_s=WRITER_TEST_OPERATION_BUDGET_S):
                    try:
                        ledger_module.SpendLedger(path)
                    except LedgerQueryDeadline as error:
                        assert type(error) is LedgerQueryDeadline
                        assert error.budget == WRITER_TEST_OPERATION_BUDGET_S
                    else:
                        raise AssertionError("schema exceeded its request deadline without refusal")
            finally:
                close_ledger_writers()


def test_writer_startup_preserves_shorter_request_deadline():
    from spendguard.store.spend_search.ledger_read import ledger_request_scope
    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "startup-request-deadline.sqlite"
        with patch.object(config, "LEDGER_STARTUP_BUDGET_S", WRITER_TEST_STARTUP_BUDGET_S), \
             patch.object(config, "open_ledger_connection", delay_test_writer_connection_open):
            try:
                with ledger_request_scope(deadline_s=WRITER_TEST_OPERATION_BUDGET_S):
                    try:
                        run_ledger_write(lambda: None, path)
                    except LedgerQueryDeadline as error:
                        assert type(error) is LedgerQueryDeadline
                        assert error.budget == WRITER_TEST_OPERATION_BUDGET_S
                    else:
                        raise AssertionError("startup exceeded its request deadline without refusal")
            finally:
                close_ledger_writers()


def test_writer_startup_outlasts_operation_budget():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "startup-success.sqlite"
        with patch.object(config, "LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S", WRITER_TEST_OPERATION_BUDGET_S), \
             patch.object(config, "LEDGER_STARTUP_BUDGET_S", WRITER_TEST_STARTUP_BUDGET_S, create=True), \
             patch.object(config, "open_ledger_connection", delay_test_writer_connection_open):
            try:
                assert run_ledger_write(lambda: True, path)
            finally:
                close_ledger_writers()


def test_ordinary_writer_keeps_operation_budget():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "ordinary.sqlite"
        with patch.object(config, "LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S", WRITER_TEST_OPERATION_BUDGET_S), \
             patch.object(config, "LEDGER_STARTUP_BUDGET_S", WRITER_TEST_STARTUP_BUDGET_S, create=True):
            try:
                run_ledger_write(lambda: None, path)
                try:
                    run_ledger_write(lambda: time.sleep(WRITER_TEST_DELAY_S), path)
                except Exception as error:
                    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline
                    assert type(error) is LedgerQueryDeadline
                else:
                    raise AssertionError("ordinary write exceeded its budget without refusal")
            finally:
                close_ledger_writers()


def test_writer_startup_and_schema_private_hooks():
    startup_called = threading.Event()
    schema_called = threading.Event()
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "hooks.sqlite"
        with patch.object(writer_module, "_ledger_writer_startup_test_hook", startup_called.set, create=True), \
             patch.object(ledger_module, "_ledger_schema_test_hook", schema_called.set, create=True):
            try:
                ledger_module.SpendLedger(path)
                assert startup_called.is_set()
                assert schema_called.is_set()
            finally:
                close_ledger_writers()


if __name__ == "__main__":
    run_writer_failure_boundary_probe()
    test_schema_write_uses_startup_budget()
    test_schema_write_refuses_after_startup_budget()
    test_writer_startup_refuses_after_startup_budget()
    test_schema_preserves_shorter_request_deadline()
    test_writer_startup_preserves_shorter_request_deadline()
    test_writer_startup_outlasts_operation_budget()
    test_ordinary_writer_keeps_operation_budget()
    test_writer_startup_and_schema_private_hooks()
