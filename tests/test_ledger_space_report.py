"""Ledger space measurements are complete, background-owned and deadline bounded."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import sqlite3
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch
from _private_module_time import ledger_budget_clock

from spendguard.manage.token_operations import lane_queue
from spendguard.store.spend_search import ledger_read

FIXTURE_ROW_COUNT = 256
FIXTURE_RETAINED_ROWS = 8
FIXTURE_PAYLOAD_BYTES = 4096
MEASUREMENT_BUDGET_SECONDS = 10.0
EXPIRED_BUDGET_SECONDS = 0
MAX_INTERRUPTED_UNIT_ATTEMPTS = 3


def build_ledger_space_fixture(path):
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY, payload BLOB)")
        connection.execute("CREATE INDEX entries_payload ON entries(payload)")
        connection.executemany("INSERT INTO entries(payload) VALUES (zeroblob(?))",
                               [(FIXTURE_PAYLOAD_BYTES,)] * FIXTURE_ROW_COUNT)
        connection.execute("DELETE FROM entries WHERE id > ?", (FIXTURE_RETAINED_ROWS,))


def test_ledger_space_accounts_for_allocated_and_free_pages():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "fixture.sqlite"
        build_ledger_space_fixture(path)
        report = ledger_read.measure_ledger_space(path, MEASUREMENT_BUDGET_SECONDS)
        assert report["status"] == "complete"
        assert report["free_bytes"] > 0
        assert report["free_share"] == report["free_bytes"] / (report["page_count"] * report["page_size"])
        assert report["tables"]["entries"]["rows"] == FIXTURE_RETAINED_ROWS
        assert any(item["name"] == "entries_payload" and item["table"] == "entries"
                   for item in report["objects"])
        assert sum(table["bytes"] for table in report["tables"].values()) + report["free_bytes"] == (
            report["page_count"] * report["page_size"])
        assert report["reclaim_estimate_bytes"] >= report["free_bytes"]
        assert report["reclaim_label"] == "ESTIMATE"


def test_ledger_space_progress_publishes_free_pages_and_resumes_each_object():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "fixture.sqlite"
        build_ledger_space_fixture(path)
        measure_object = ledger_read._measure_ledger_space_object
        reports = []
        frozen_at = time.monotonic()
        with patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
             patch.object(lane_queue.config, "db_path", return_value=path), \
             ledger_budget_clock(lambda: frozen_at, lane_queue):
            while True:
                calls = 0

                def interrupt_after_one(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls > 1:
                        raise ledger_read.LedgerReadTimeout(MEASUREMENT_BUDGET_SECONDS)
                    return measure_object(*args, **kwargs)

                with patch.object(ledger_read, "_measure_ledger_space_object", side_effect=interrupt_after_one):
                    lane_queue.maintain_ledger_space_report(budget_seconds=MEASUREMENT_BUDGET_SECONDS)
                report = lane_queue.read_ledger_space_report()
                reports.append(report)
                if report["status"] == "complete":
                    break
                assert report["status"] == "in progress"
                assert report["cycle"]["cursor"] == len(reports)
                assert len(reports) <= report["object_count"]
        first = reports[0]
        assert len(reports) > 1
        assert first["free_bytes"] > 0
        assert first["free_share"] == first["free_bytes"] / (first["page_count"] * first["page_size"])
        assert first["measured_count"] == 1
        assert first["object_count"] > first["measured_count"]
        assert sum(table["bytes"] for table in report["tables"].values()) + report["free_bytes"] == (
            report["page_count"] * report["page_size"])
        assert report["tables"]["entries"]["rows"] == FIXTURE_RETAINED_ROWS


def complete_ledger_space_with_interrupted_unit(path, unit_name):
    measure_unit = getattr(ledger_read, unit_name)

    def interrupt_entries(ledger_path, descriptor, budget):
        if descriptor["name"] == "entries":
            raise ledger_read.LedgerReadTimeout(budget)
        return measure_unit(ledger_path, descriptor, budget)

    cycle = None
    attempts = 0
    with patch.object(ledger_read, unit_name, side_effect=interrupt_entries):
        while True:
            attempts += 1
            report = ledger_read.measure_ledger_space(path, MEASUREMENT_BUDGET_SECONDS, cycle=cycle)
            if report["status"] == "complete":
                return report
            assert report["status"] == "in progress"
            assert attempts <= report["object_count"] * MAX_INTERRUPTED_UNIT_ATTEMPTS
            cycle = report["cycle"]


def test_ledger_space_oversized_object_has_named_gap():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "fixture.sqlite"
        build_ledger_space_fixture(path)
        report = complete_ledger_space_with_interrupted_unit(path, "_measure_ledger_space_object")
        assert "entries (size): exceeds tick budget" in report["gaps"]
        assert all(item["name"] != "entries" for item in report["objects"])
        assert report["tables"]["entries"]["rows"] == FIXTURE_RETAINED_ROWS


def test_ledger_space_row_timeout_retains_measured_object_size():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "fixture.sqlite"
        build_ledger_space_fixture(path)
        report = complete_ledger_space_with_interrupted_unit(path, "_measure_ledger_space_rows")
        assert "entries (rows): exceeds tick budget" in report["gaps"]
        assert next(item for item in report["objects"] if item["name"] == "entries")["bytes"] > 0
        assert report["tables"]["entries"]["rows"] is None
        assert sum(table["bytes"] for table in report["tables"].values()) + report["free_bytes"] == (
            report["page_count"] * report["page_size"])


def test_ledger_space_report_read_never_opens_ledger():
    with tempfile.TemporaryDirectory() as directory:
        with patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
             patch("spendguard.store.configuration.open_ledger_connection", side_effect=AssertionError("ledger opened")), \
             patch("spendguard.store.configuration.open_ledger_maintenance_connection", side_effect=AssertionError("ledger opened")):
            assert lane_queue.read_ledger_space_report()["status"] == "not yet measured"
            lane_queue.record_background_maintenance_outcome("ledger_space", {"status": "complete"}, 0)
            assert lane_queue.read_ledger_space_report()["status"] == "complete"


def test_ledger_space_expired_budget_records_deferred():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "fixture.sqlite"
        build_ledger_space_fixture(path)
        with patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
             patch.object(lane_queue.config, "db_path", return_value=path):
            lane_queue.maintain_ledger_space_report(budget_seconds=EXPIRED_BUDGET_SECONDS)
            result = lane_queue.read_background_maintenance_status()["latest"]["ledger_space"]["result"]
            assert result["status"] == "deferred"
            assert "tables" not in result


def test_ledger_space_deferred_attempt_resumes_next_tick():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "fixture.sqlite"
        build_ledger_space_fixture(path)
        frozen_at = time.monotonic()
        with patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
             patch.object(lane_queue.config, "db_path", return_value=path), \
             ledger_budget_clock(lambda: frozen_at, lane_queue):
            lane_queue.maintain_ledger_space_report(budget_seconds=EXPIRED_BUDGET_SECONDS)
            assert lane_queue.read_ledger_space_report()["status"] == "deferred"
            lane_queue.maintain_ledger_space_report(budget_seconds=MEASUREMENT_BUDGET_SECONDS)
            assert lane_queue.read_ledger_space_report()["status"] == "complete"


def test_ledger_space_deferred_retains_previous_measurement():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "fixture.sqlite"
        build_ledger_space_fixture(path)
        frozen_at = time.monotonic()
        with patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
             patch.object(lane_queue.config, "db_path", return_value=path), \
             patch.object(lane_queue, "_qcfg", return_value=0), \
             ledger_budget_clock(lambda: frozen_at, lane_queue):
            lane_queue.maintain_ledger_space_report(budget_seconds=MEASUREMENT_BUDGET_SECONDS)
            measured = lane_queue.read_ledger_space_report()
            assert measured["status"] == "complete"
            lane_queue.maintain_ledger_space_report(budget_seconds=EXPIRED_BUDGET_SECONDS)
            assert lane_queue.read_background_maintenance_status()["latest"]["ledger_space"]["result"]["status"] == "deferred"
            deferred = lane_queue.read_ledger_space_report()
            assert deferred["status"] == "deferred"
            assert deferred["last_complete"] == measured


def test_ledger_space_reports_unavailable_dbstat():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "fixture.sqlite"
        build_ledger_space_fixture(path)
        open_bounded = ledger_read._ledger_read_connection

        @contextmanager
        def connection_without_dbstat(*args, **kwargs):
            with open_bounded(*args, **kwargs) as connection:
                class WithoutDbstat:
                    def execute(self, statement, *parameters):
                        if "pragma_module_list" in statement.lower():
                            return MagicMock(fetchone=MagicMock(return_value=None))
                        return connection.execute(statement, *parameters)

                yield WithoutDbstat()

        with patch.object(ledger_read, "_ledger_read_connection", connection_without_dbstat):
            assert ledger_read.measure_ledger_space(path, MEASUREMENT_BUDGET_SECONDS)["status"] == "UNAVAILABLE"


def test_ledger_space_runs_only_during_background_owner_tick():
    with patch.object(lane_queue, "queue_management_plan", return_value={"ready_pending": 0}), \
         patch.object(lane_queue, "_overloaded", return_value=False), \
         patch.object(lane_queue, "reclaim_expired_leases", return_value={}), \
         patch.object(lane_queue, "purge", return_value={}), \
         patch.object(lane_queue, "queue_depth", return_value={"pending": 0}), \
         patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
         patch.object(lane_queue, "_release_drain_lock"), \
         patch.object(lane_queue, "record_background_maintenance_outcome"), \
         patch.object(lane_queue, "run_recorded_background_maintenance"), \
         patch.object(lane_queue, "maintain_ledger_space_report", create=True) as measure:
        lane_queue.manage_queue_tick(execute=True, process=False)
        measure.assert_not_called()
        report = lane_queue.manage_queue_tick(execute=True, process=False, background_maintenance=True)
        assert not report["maintenance_errors"], report["maintenance_errors"]
        measure.assert_called_once()
        assert 0 < measure.call_args.kwargs["budget_seconds"] <= lane_queue.QUEUE_MAINTENANCE_TICK_BUDGET_SECONDS_DEFAULT


if __name__ == "__main__":
    test_ledger_space_accounts_for_allocated_and_free_pages()
    test_ledger_space_progress_publishes_free_pages_and_resumes_each_object()
    test_ledger_space_oversized_object_has_named_gap()
    test_ledger_space_row_timeout_retains_measured_object_size()
    test_ledger_space_report_read_never_opens_ledger()
    test_ledger_space_expired_budget_records_deferred()
    test_ledger_space_deferred_attempt_resumes_next_tick()
    test_ledger_space_deferred_retains_previous_measurement()
    test_ledger_space_reports_unavailable_dbstat()
    test_ledger_space_runs_only_during_background_owner_tick()
