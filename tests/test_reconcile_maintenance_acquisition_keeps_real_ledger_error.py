"""Acquisition preserves ledger refusals while translating actual deadlines."""
from pathlib import Path
import pickle
import sqlite3
import sys
import tempfile
import traceback
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import config, ledger_sync, ledger_writer, reconcile_maintenance_owner as maintenance
from spendguard.store.spend_search.ledger_read_contracts import (
    LedgerQueryDeadline, LedgerReadSchemaError, LedgerReadTimeout,
    LedgerRequestAbandoned, LedgerSettlementIncomplete,
)
from _script_checks import seed_test_spend_event

ACQUISITION_JUNK_CONTENT = b"not a sqlite database"
ACQUISITION_MISSING_SQL = "SELECT * FROM spend_events"
ACQUISITION_JUNK_TEXT = "file is not a database"
ACQUISITION_MISSING_TEXT = "no such table: spend_events"
ACQUISITION_TEST_DATABASE = "acquisition.sqlite"
ACQUISITION_TEST_BUDGET = 120
ACQUISITION_QUERY_BUDGET = 7
ACQUISITION_SCHEMA_TEXT = "injected acquisition schema refusal"
ACQUISITION_ABANDONED_TEXT = "injected acquisition abandonment"
ACQUISITION_INCOMPLETE_COUNT = 3
ACQUISITION_INPUT_FLOOR = "1.25"
ACQUISITION_DAY = "2026-06-03"
ACQUISITION_PROVIDER = "openai"
ACQUISITION_MODEL = "gpt-5.5"
ACQUISITION_KIND = "batch"
ACQUISITION_ESTIMATE = 2
ACQUISITION_BILLED = 1
ACQUISITION_ZERO = 0
ACQUISITION_TIMESTAMP_SUFFIX = "T00:00:00+00:00"
ACQUISITION_DEDUP_FIELDS = ("project",)
ACQUISITION_SNAPSHOT_SQL = (
    "SELECT * FROM spend_events ORDER BY id",
    "SELECT * FROM spend_audit ORDER BY rowid",
)


def assert_acquisition_refusal_preserved(injected):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / ACQUISITION_TEST_DATABASE
        with patch.object(ledger_writer, "exclusive_ledger_writer_connection", side_effect=injected):
            try:
                with maintenance.owned_reconcile_maintenance_connection(path, time_budget=ACQUISITION_TEST_BUDGET):
                    raise AssertionError("acquisition unexpectedly succeeded")
            except Exception as error:
                assert type(error) is type(injected), (type(error), error)
                assert str(error) == str(injected), f"observed {type(error).__name__}: {error}"
                assert not isinstance(error, (maintenance.ReconcileMaintenanceDeadline, LedgerReadTimeout)), f"observed {type(error).__name__}: {error}"
                assert "wall-clock budget" not in str(error), f"observed {type(error).__name__}: {error}"


def acquisition_schema_error_keeps_class_and_text():
    assert_acquisition_refusal_preserved(LedgerReadSchemaError(ACQUISITION_SCHEMA_TEXT))


def acquisition_abandoned_error_keeps_class_and_text():
    assert_acquisition_refusal_preserved(LedgerRequestAbandoned(ACQUISITION_ABANDONED_TEXT))


def acquisition_incomplete_error_keeps_class_and_text():
    assert_acquisition_refusal_preserved(LedgerSettlementIncomplete(
        ACQUISITION_INCOMPLETE_COUNT, ACQUISITION_INPUT_FLOOR))


def acquisition_timeout_still_reports_maintenance_deadline():
    injected = LedgerQueryDeadline(ACQUISITION_QUERY_BUDGET)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / ACQUISITION_TEST_DATABASE
        with patch.object(ledger_writer, "exclusive_ledger_writer_connection", side_effect=injected):
            try:
                with maintenance.owned_reconcile_maintenance_connection(path, time_budget=ACQUISITION_TEST_BUDGET):
                    raise AssertionError("acquisition unexpectedly succeeded")
            except maintenance.ReconcileMaintenanceDeadline as error:
                assert error.budget == ACQUISITION_TEST_BUDGET, f"observed {type(error).__name__}: {error}"
                assert error.__cause__ is injected, f"observed {type(error).__name__}: {error}"
            else:
                raise AssertionError("deadline was not raised")


def true_down_aborts_without_correcting_on_acquisition_schema_error():
    seed_test_spend_event(ACQUISITION_DAY, ACQUISITION_PROVIDER, ACQUISITION_MODEL,
                          ACQUISITION_KIND, ACQUISITION_ESTIMATE, __name__,
                          timestamp_suffix=ACQUISITION_TIMESTAMP_SUFFIX, source=__name__,
                          dedup_fields=ACQUISITION_DEDUP_FIELDS)
    billed = {ACQUISITION_PROVIDER: [(ACQUISITION_PROVIDER, ACQUISITION_MODEL, ACQUISITION_BILLED,
                                     ACQUISITION_ZERO, ACQUISITION_ZERO, ACQUISITION_DAY, __name__)]}

    def capture_acquisition_ledger_rows():
        with config.managed_ledger_read_connection(config.db_path()) as connection:
            return tuple(tuple(tuple(row) for row in connection.execute(sql)) for sql in ACQUISITION_SNAPSHOT_SQL)

    before = capture_acquisition_ledger_rows()
    assert before[0], "fixture must contain a spend event"
    before_bytes = pickle.dumps(before)
    injected = LedgerReadSchemaError(ACQUISITION_SCHEMA_TEXT)
    try:
        with patch.object(ledger_writer, "exclusive_ledger_writer_connection", side_effect=injected):
            ledger_sync.true_down(ACQUISITION_DAY, billed_rows=billed)
    except Exception as error:
        assert type(error) is LedgerReadSchemaError, (type(error), error)
        assert str(error) == ACQUISITION_SCHEMA_TEXT, f"observed {type(error).__name__}: {error}"
    else:
        raise AssertionError("true_down unexpectedly succeeded")
    assert pickle.dumps(capture_acquisition_ledger_rows()) == before_bytes, 'assertion failed: pickle.dumps(capture_acquisition_ledger_rows()) == before_bytes'


def real_damaged_ledger_is_never_called_a_maintenance_deadline():
    for junk in (True, False):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ACQUISITION_TEST_DATABASE
            if junk:
                path.write_bytes(ACQUISITION_JUNK_CONTENT)
            else:
                with sqlite3.connect(path):
                    pass
            try:
                with maintenance.owned_reconcile_maintenance_connection(path, time_budget=ACQUISITION_TEST_BUDGET) as owner:
                    owner.execute(ACQUISITION_MISSING_SQL).fetchall()
            except Exception as error:
                print(f"damaged ledger: {type(error).__name__}: {error}", flush=True)
                expected = ACQUISITION_JUNK_TEXT if junk else ACQUISITION_MISSING_TEXT
                assert isinstance(error, sqlite3.DatabaseError), f"{type(error).__name__}: {error}"
                assert not isinstance(error, maintenance.ReconcileMaintenanceDeadline), f"{type(error).__name__}: {error}"
                assert expected in str(error), f"{type(error).__name__}: {error}"
            else:
                raise AssertionError("damaged ledger unexpectedly succeeded")


if __name__ == "__main__":
    failures = []
    for case in (acquisition_schema_error_keeps_class_and_text,
                 acquisition_abandoned_error_keeps_class_and_text,
                 acquisition_incomplete_error_keeps_class_and_text,
                 acquisition_timeout_still_reports_maintenance_deadline,
                 true_down_aborts_without_correcting_on_acquisition_schema_error,
                 real_damaged_ledger_is_never_called_a_maintenance_deadline):
        try:
            case()
            print(f"[OK] {case.__name__}: passed", flush=True)
        except Exception as error:
            failures.append(case.__name__)
            print(f"[FAIL] {case.__name__}: {type(error).__name__}: {error}", flush=True)
            traceback.print_exc()
    sys.exit(bool(failures))
