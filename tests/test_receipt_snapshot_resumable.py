"""Resumable receipt cells survive a budget deferral and expire on invalidation."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-resume-")

import datetime  # noqa: E402
import json  # noqa: E402
import sqlite3  # noqa: E402
import threading  # noqa: E402
from contextlib import ExitStack, contextmanager, nullcontext  # noqa: E402
from pathlib import Path  # noqa: E402
from tempfile import TemporaryDirectory  # noqa: E402
from unittest.mock import Mock, patch  # noqa: E402

from _private_module_time import ledger_budget_clock
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.analyze.spend_reporting import receipt_snapshot_materializer as materializer, receipt_render  # noqa: E402
from spendguard.manage import admission  # noqa: E402
from spendguard.store import money_ledger, spend_search  # noqa: E402
from spendguard.store.money_ledger import ledger_writer  # noqa: E402
from spendguard.store.spend_search import LedgerQueryDeadline  # noqa: E402

RESUME_BUDGET_SECONDS = 60
RESUME_MAINTENANCE_INTERVAL_SECONDS = 300
RESUME_COUNTER = 11
RESUME_MONOTONIC_START = 100
PUBLICATION_CLOCK_START = datetime.datetime(2026, 12, 15, 23, 59, 59, tzinfo=datetime.timezone.utc)


def test_receipt_generation_for_calls_only_and_uninitialized_ledger():
    with sqlite3.connect(":memory:") as connection:
        assert money_ledger.read_closed_day_change_counter(connection) == 0
        connection.execute("CREATE TABLE spend_events (day TEXT)")
        try:
            money_ledger.read_closed_day_change_counter(connection)
        except sqlite3.OperationalError:
            pass
        else:
            raise AssertionError("an existing ledger without rollup state must not look empty")


def test_receipt_generation_schema_failure_defers():
    with patch.object(spend_search, "resolve__ledger_read_connection",
                      side_effect=spend_search.LedgerReadSchemaError("generation unavailable")):
        result = materializer.refresh_receipt_render_snapshot(deadline_s=RESUME_BUDGET_SECONDS)
    assert result["status"] == "deferred"
    assert result["reason"] == "rollup_generation_unavailable"


def exercise_receipt_resume_invalidation(change):
    """Interrupt twice; only invalidation should recompute the completed global estimate cell."""
    counter = [RESUME_COUNTER]
    estimate_calls = []
    with TemporaryDirectory() as directory, ExitStack() as stack:
        path = Path(directory) / "receipt.json"
        stack.enter_context(ledger_budget_clock(
            Mock(return_value=RESUME_MONOTONIC_START), materializer))
        stack.enter_context(patch.object(materializer, "_receipt_aggregate_cache_path", return_value=path))
        stack.enter_context(patch.object(admission, "receipt_snapshot_closed_days_ready", return_value=True))
        stack.enter_context(patch.object(materializer, "_est_cells", side_effect=lambda: estimate_calls.append(True) or []))
        stack.enter_context(patch.object(spend_search, "resolve__ledger_read_connection", return_value=nullcontext(None)))
        stack.enter_context(patch.object(money_ledger, "read_closed_day_change_counter", side_effect=lambda connection: counter[0]))
        stack.enter_context(patch.object(materializer, "tally", side_effect=LedgerQueryDeadline(RESUME_BUDGET_SECONDS)))
        first = materializer.refresh_receipt_render_snapshot(deadline_s=RESUME_BUDGET_SECONDS,
                                                              maintenance_interval_s=RESUME_MAINTENANCE_INTERVAL_SECONDS)
        assert first["status"] == "deferred" and first["cells_done"] > 0
        assert first["cells_total"] > first["cells_done"]
        partial_path = path.with_name(path.name + ".partial")
        partial = json.loads(partial_path.read_text())
        assert partial[materializer.RECEIPT_PARTIAL_KEY]["cells"]["est_cells"]["computed_at"]
        if change == "counter":
            counter[0] += 1
        elif change == "day":
            partial[materializer.RECEIPT_PARTIAL_KEY]["generation"][0] = (
                datetime.date.today() - datetime.timedelta(days=1)).isoformat()
            partial_path.write_text(json.dumps(partial))
        elif change in ("age", "progress"):
            partial[materializer.RECEIPT_PARTIAL_KEY]["created_at"] = (
                datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
                    seconds=RESUME_MAINTENANCE_INTERVAL_SECONDS *
                    (materializer.RECEIPT_PARTIAL_MAX_MAINTENANCE_INTERVALS + 1))).isoformat()
            if change == "age":
                for cell in partial[materializer.RECEIPT_PARTIAL_KEY]["cells"].values():
                    cell["computed_at"] = partial[materializer.RECEIPT_PARTIAL_KEY]["created_at"]
            partial_path.write_text(json.dumps(partial))
        second = materializer.refresh_receipt_render_snapshot(deadline_s=RESUME_BUDGET_SECONDS,
                                                               maintenance_interval_s=RESUME_MAINTENANCE_INTERVAL_SECONDS)
        assert second["status"] == "deferred"
        assert len(estimate_calls) == (1 if change in (None, "progress") else 2)


def test_receipt_resumes_completed_cells():
    exercise_receipt_resume_invalidation(None)


def test_receipt_discards_cells_after_counter_change():
    exercise_receipt_resume_invalidation("counter")


def test_receipt_discards_cells_after_open_day_change():
    exercise_receipt_resume_invalidation("day")


def test_receipt_discards_over_age_cells():
    exercise_receipt_resume_invalidation("age")


def test_receipt_keeps_old_partial_with_recent_progress():
    exercise_receipt_resume_invalidation("progress")


def test_receipt_discards_generation_when_midnight_arrives_at_publication():
    real_datetime = datetime.datetime
    clock = [PUBLICATION_CLOCK_START]

    class PublicationClock(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

    with TemporaryDirectory() as directory, ExitStack() as stack:
        path = Path(directory) / "receipt.json"
        previous_snapshot = json.dumps({"render_snapshot": {"as_of": PUBLICATION_CLOCK_START.isoformat()}})
        path.write_text(previous_snapshot)
        stack.enter_context(ledger_budget_clock(
            Mock(return_value=RESUME_MONOTONIC_START), materializer))
        stack.enter_context(patch.object(materializer, "_receipt_aggregate_cache_path", return_value=path))
        stack.enter_context(patch.object(materializer._dt, "datetime", PublicationClock))
        stack.enter_context(patch.object(admission, "receipt_snapshot_closed_days_ready", return_value=True))
        stack.enter_context(patch.object(admission, "receipt_flow_project", return_value=None))
        stack.enter_context(patch.object(admission, "receipt_snapshot_projects", return_value=[]))
        stack.enter_context(patch.object(spend_search, "resolve__ledger_read_connection", return_value=nullcontext(None)))
        stack.enter_context(patch.object(money_ledger, "read_closed_day_change_counter", return_value=RESUME_COUNTER))
        stack.enter_context(patch.object(materializer, "_est_cells", return_value=[]))
        stack.enter_context(patch.object(materializer, "_est_by_source", return_value={}))
        stack.enter_context(patch.object(materializer, "tally", return_value={}))
        stack.enter_context(patch.object(receipt_render, "_saved_lines", return_value=[]))
        stack.enter_context(patch.object(materializer, "_asof_label", return_value=""))
        stack.enter_context(patch.object(receipt_render, "render_line", return_value=""))
        update_json = materializer.config.update_json

        def cross_midnight_before_replace(*args, **kwargs):
            if kwargs.get("reason") == "receipt render snapshot":
                before_replace = kwargs["before_replace"]

                def advance_publication_clock():
                    clock[0] += datetime.timedelta(seconds=1)
                    before_replace()

                kwargs["before_replace"] = advance_publication_clock
            return update_json(*args, **kwargs)

        stack.enter_context(patch.object(materializer.config, "update_json", side_effect=cross_midnight_before_replace))
        result = materializer.refresh_receipt_render_snapshot(deadline_s=RESUME_BUDGET_SECONDS,
                                                               maintenance_interval_s=RESUME_MAINTENANCE_INTERVAL_SECONDS)
        assert result["status"] == "deferred"
        assert path.read_text() == previous_snapshot
        assert not path.with_name(path.name + ".partial").exists()
        assert result["reason"] == "generation_changed"


def test_receipt_resume_publishes_same_cells_as_uninterrupted():
    with TemporaryDirectory() as directory, ExitStack() as stack:
        path = Path(directory) / "receipt.json"
        stack.enter_context(patch.object(materializer, "_receipt_aggregate_cache_path", return_value=path))
        stack.enter_context(ledger_budget_clock(
            Mock(return_value=RESUME_MONOTONIC_START), materializer))
        stack.enter_context(patch.object(admission, "receipt_snapshot_closed_days_ready", return_value=True))
        stack.enter_context(patch.object(admission, "receipt_flow_project", return_value=None))
        stack.enter_context(patch.object(admission, "receipt_snapshot_projects", return_value=[]))
        stack.enter_context(patch.object(spend_search, "resolve__ledger_read_connection", return_value=nullcontext(None)))
        stack.enter_context(patch.object(money_ledger, "read_closed_day_change_counter", return_value=RESUME_COUNTER))
        stack.enter_context(patch.object(materializer, "tally", return_value={}))
        stack.enter_context(patch.object(receipt_render, "_saved_lines", return_value=[]))
        stack.enter_context(patch.object(materializer, "_asof_label", return_value=""))
        stack.enter_context(patch.object(receipt_render, "render_line", return_value=""))
        cell = stack.enter_context(patch.object(materializer, "_est_cells", return_value=[]))
        stack.enter_context(patch.object(materializer, "_est_by_source", return_value={}))
        update_json = materializer.config.update_json
        writer_started = threading.Event()
        writer_contending = threading.Event()
        writer_finished = threading.Event()
        writers = []
        original_writer_lock = ledger_writer.deadline_ledger_writer_lock

        @contextmanager
        def observe_receipt_writer_lock(lock, **kwargs):
            if (threading.current_thread() in writers
                    and lock is not ledger_writer._ledger_writer_registry_lock):
                acquired_early = lock.acquire(blocking=False)
                if acquired_early:
                    lock.release()
                assert not acquired_early, "receipt writer reached an already released admission lock"
                writer_contending.set()
            with original_writer_lock(lock, **kwargs):
                yield

        stack.enter_context(patch.object(ledger_writer, "deadline_ledger_writer_lock", observe_receipt_writer_lock))

        def race_receipt_publication(*args, **kwargs):
            if kwargs.get("reason") == "receipt render snapshot" and not writers:
                before_replace = kwargs["before_replace"]

                def contend_after_receipt_validation():
                    before_replace()
                    def write_after_receipt_validation():
                        writer_started.set()
                        money_ledger.run_ledger_write(lambda: None)
                        writer_finished.set()

                    writer = threading.Thread(target=write_after_receipt_validation)
                    writers.append(writer)
                    writer.start()
                    assert writer_started.wait(scaled_test_hang_guard_seconds())
                    assert writer_contending.wait(scaled_test_hang_guard_seconds())
                    assert not writer_finished.is_set()

                kwargs["before_replace"] = contend_after_receipt_validation
            return update_json(*args, **kwargs)

        stack.enter_context(patch.object(materializer.config, "update_json", side_effect=race_receipt_publication))
        whole = materializer.refresh_receipt_render_snapshot(deadline_s=RESUME_BUDGET_SECONDS,
                                                              maintenance_interval_s=RESUME_MAINTENANCE_INTERVAL_SECONDS)
        writers[0].join(scaled_test_hang_guard_seconds())
        assert writer_finished.is_set() and not writers[0].is_alive()
        assert "as_of" in whole
        path.unlink()
        cell.side_effect = LedgerQueryDeadline(RESUME_BUDGET_SECONDS)
        deferred = materializer.refresh_receipt_render_snapshot(deadline_s=RESUME_BUDGET_SECONDS,
                                                                 maintenance_interval_s=RESUME_MAINTENANCE_INTERVAL_SECONDS)
        assert deferred["status"] == "deferred"
        cell.side_effect = None
        resumed = materializer.refresh_receipt_render_snapshot(deadline_s=RESUME_BUDGET_SECONDS,
                                                                maintenance_interval_s=RESUME_MAINTENANCE_INTERVAL_SECONDS)
        for snapshot in (whole, resumed):
            snapshot.pop("as_of")
            # This fixture has no ledger tables, so some sections fail; each failure carries its own time.
            assert len(snapshot.pop("failures")) == len(snapshot["failed_sections"])
            for failed_section in snapshot["failed_sections"].values():
                failed_section.pop("failed_at")
        assert resumed == whole
        assert not path.with_name(path.name + ".partial").exists()


def test_receipt_checkpoint_batches_completed_cells_on_deferral():
    with TemporaryDirectory() as directory, ExitStack() as stack:
        path = Path(directory) / "receipt.json"
        stack.enter_context(patch.object(materializer, "_receipt_aggregate_cache_path", return_value=path))
        stack.enter_context(ledger_budget_clock(
            Mock(return_value=RESUME_MONOTONIC_START), materializer))
        stack.enter_context(patch.object(admission, "receipt_snapshot_closed_days_ready", return_value=True))
        stack.enter_context(patch.object(admission, "receipt_flow_project", return_value=None))
        stack.enter_context(patch.object(materializer, "_est_cells", return_value=[]))
        stack.enter_context(patch.object(materializer, "tally", side_effect=LedgerQueryDeadline(RESUME_BUDGET_SECONDS)))
        stack.enter_context(patch.object(spend_search, "resolve__ledger_read_connection", return_value=nullcontext(None)))
        stack.enter_context(patch.object(money_ledger, "read_closed_day_change_counter", return_value=RESUME_COUNTER))
        original = materializer.config.update_json
        writes = []
        def count_checkpoint(*args, **kwargs):
            if kwargs.get("reason") == "receipt render partial":
                writes.append(True)
            return original(*args, **kwargs)
        stack.enter_context(patch.object(materializer.config, "update_json", side_effect=count_checkpoint))
        result = materializer.refresh_receipt_render_snapshot(deadline_s=RESUME_BUDGET_SECONDS)
        assert result["status"] == "deferred"
        assert len(writes) == 1
        saved = json.loads(path.with_name(path.name + ".partial").read_text())[materializer.RECEIPT_PARTIAL_KEY]
        assert "est_cells" in saved["cells"]


if __name__ == "__main__":
    test_receipt_checkpoint_batches_completed_cells_on_deferral()
    test_receipt_generation_for_calls_only_and_uninitialized_ledger()
    test_receipt_generation_schema_failure_defers()
    test_receipt_resumes_completed_cells()
    test_receipt_discards_cells_after_counter_change()
    test_receipt_discards_cells_after_open_day_change()
    test_receipt_discards_over_age_cells()
    test_receipt_keeps_old_partial_with_recent_progress()
    test_receipt_discards_generation_when_midnight_arrives_at_publication()
    test_receipt_resume_publishes_same_cells_as_uninterrupted()
