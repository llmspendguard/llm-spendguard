"""Acquisition preserves ledger refusals while translating actual deadlines."""
from pathlib import Path
import pickle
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
                assert str(error) == str(injected)
                assert not isinstance(error, (maintenance.ReconcileMaintenanceDeadline, LedgerReadTimeout))
                assert "wall-clock budget" not in str(error)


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
                assert error.budget == ACQUISITION_TEST_BUDGET
                assert error.__cause__ is injected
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
        assert str(error) == ACQUISITION_SCHEMA_TEXT
    else:
        raise AssertionError("true_down unexpectedly succeeded")
    assert pickle.dumps(capture_acquisition_ledger_rows()) == before_bytes


if __name__ == "__main__":
    failures = []
    for case in (acquisition_schema_error_keeps_class_and_text,
                 acquisition_abandoned_error_keeps_class_and_text,
                 acquisition_incomplete_error_keeps_class_and_text,
                 acquisition_timeout_still_reports_maintenance_deadline,
                 true_down_aborts_without_correcting_on_acquisition_schema_error):
        try:
            case()
            print(f"[OK] {case.__name__}: passed", flush=True)
        except Exception as error:
            failures.append(case.__name__)
            print(f"[FAIL] {case.__name__}: {type(error).__name__}: {error}", flush=True)
            traceback.print_exc()
    sys.exit(bool(failures))
