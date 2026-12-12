"""Concurrent admission waits for connection releases and respects request deadlines."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ledger-admission-reclamation-join-")
import os
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch

from _runner_budget_calibration import measure_isolated_runner_budget_scale

_, runner_budget_scale = measure_isolated_runner_budget_scale()
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp())

import spendguard
from spendguard import config, ledger_read
from spendguard.store.configuration import ledger_connection

RECLAMATION_JOIN_CONNECTION_LIMIT = 2
RECLAMATION_JOIN_WAIT_S = 90.0
RECLAMATION_JOIN_ADMISSION_WAIT_S = 10.0
RECLAMATION_JOIN_REQUEST_BUDGET_S = 0.1
RECLAMATION_JOIN_DATABASE_NAME = "reclamation-join.sqlite"


def run_ledger_admission_reclamation_join_guard():
    spendguard.require()
    original_generation = ledger_connection._LEDGER_ADMISSION
    ledger_connection._LEDGER_ADMISSION = ledger_connection._LedgerAdmissionGeneration()
    started = [threading.Event() for _ in range(RECLAMATION_JOIN_CONNECTION_LIMIT)]
    admitted = []
    failures = []
    held = []
    workers = []
    try:
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(ledger_connection, "ledger_connection_limit", return_value=RECLAMATION_JOIN_CONNECTION_LIMIT), \
                patch.object(ledger_connection, "_cfg_get", return_value=RECLAMATION_JOIN_ADMISSION_WAIT_S):
            database = Path(directory) / RECLAMATION_JOIN_DATABASE_NAME
            for _ in range(RECLAMATION_JOIN_CONNECTION_LIMIT):
                held.append(config.open_ledger_connection(database, tune=False))

            def attempt_reclamation_join_admission(event):
                event.set()
                try:
                    admitted.append(config.open_ledger_connection(database, tune=False))
                except BaseException as error:
                    failures.append(error)

            for event in started:
                worker = threading.Thread(target=attempt_reclamation_join_admission, args=(event,))
                workers.append(worker)
                worker.start()
            assert all(event.wait(RECLAMATION_JOIN_WAIT_S) for event in started)
            request_start = time.monotonic()
            try:
                config.open_ledger_connection(
                    database, tune=False, deadline_at=request_start + RECLAMATION_JOIN_REQUEST_BUDGET_S)
            except ledger_read.LedgerQueryDeadline:
                pass
            else:
                raise AssertionError("request admission must refuse the occupied ceiling")
            assert time.monotonic() - request_start < RECLAMATION_JOIN_ADMISSION_WAIT_S * runner_budget_scale
            assert not admitted and not failures, (admitted, failures)
            for connection in held:
                connection.close()
            for worker in workers:
                worker.join(RECLAMATION_JOIN_WAIT_S)
            assert not any(worker.is_alive() for worker in workers)
            assert not failures, failures
            assert len(admitted) == RECLAMATION_JOIN_CONNECTION_LIMIT
            assert config.ledger_connection_count() == len(admitted)
    finally:
        for connection in held:
            connection.close()
        for worker in workers:
            worker.join(RECLAMATION_JOIN_WAIT_S)
        for connection in admitted:
            connection.close()
        ledger_connection._LEDGER_ADMISSION = original_generation
    print("ledger admission reclamation join: PASS")


if __name__ == "__main__":
    run_ledger_admission_reclamation_join_guard()
