"""A timed-out refresh must not publish a partial receipt snapshot."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-refresh-deadline-")

from pathlib import Path  # noqa: E402
import time  # noqa: E402
import os  # noqa: E402
import sqlite3  # noqa: E402
from unittest.mock import patch  # noqa: E402

from spendguard.analyze.spend_reporting import receipt_snapshot_materializer, receipt_tally  # noqa: E402
from spendguard.store.spend_search import LedgerQueryDeadline  # noqa: E402

RECEIPT_EXPIRED_BUDGET_SECONDS = 0.0
RECEIPT_ADEQUATE_BUDGET_SECONDS = 60.0
RECEIPT_ACTIVE_QUERY_BUDGET_SECONDS = 0.25
RECEIPT_SLICE_RETRY_BUDGET_SECONDS = 2.0
RECEIPT_PREVIOUS_BYTES = b'{"render_snapshot":{"as_of":"previous"}}\n'
RECEIPT_INTERRUPTIBLE_LEDGER_NAME = "interruptible-query.db"
RECEIPT_TIMING_PROJECTS = ("timing-project-alpha", "timing-project-beta")
RECEIPT_TIMING_DELAY_SECONDS = 0.01
RECEIPT_DIAGNOSTIC_TEST_BATCH_SIZE = 2
RECEIPT_DIAGNOSTIC_TEST_PROJECT_COUNT = 5
RECEIPT_DIAGNOSTIC_SCALE_PROJECT_COUNT = 35_000
RECEIPT_DIAGNOSTIC_CLOCK_STEP_SECONDS = 1 / 1024
RECEIPT_DIAGNOSTIC_CLOCK_BUDGET_SECONDS = 5
RECEIPT_DIAGNOSTIC_CLOCK_WORK_TICKS = 7
RECEIPT_DIAGNOSTIC_CLOCK_START_MARGIN_SECONDS = 0.001
RECEIPT_SLICE_RETRY_PROJECT_COUNT = 512


def test_receipt_refresh_deadline_preserves_previous_snapshot():
    path = Path(receipt_tally._receipt_aggregate_cache_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(RECEIPT_PREVIOUS_BYTES)
    result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
        deadline_s=RECEIPT_EXPIRED_BUDGET_SECONDS)
    assert result["status"] == "deferred"
    assert isinstance(result["cell_seconds"], dict)
    assert path.read_bytes() == RECEIPT_PREVIOUS_BYTES


def test_receipt_refresh_interrupted_read_preserves_previous_snapshot():
    path = Path(receipt_tally._receipt_aggregate_cache_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(RECEIPT_PREVIOUS_BYTES)
    with patch.object(receipt_snapshot_materializer, "_est_cells",
                      side_effect=LedgerQueryDeadline(RECEIPT_ADEQUATE_BUDGET_SECONDS)):
        result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
            deadline_s=RECEIPT_ADEQUATE_BUDGET_SECONDS)
    assert result["status"] == "deferred"
    assert isinstance(result["cell_seconds"], dict)
    assert path.read_bytes() == RECEIPT_PREVIOUS_BYTES


def test_receipt_refresh_reports_interrupted_cell_timing():
    def interrupt_slow_cell():
        time.sleep(RECEIPT_TIMING_DELAY_SECONDS)
        raise LedgerQueryDeadline(RECEIPT_ADEQUATE_BUDGET_SECONDS)

    with patch.object(receipt_snapshot_materializer, "_est_cells", side_effect=interrupt_slow_cell):
        result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
            deadline_s=RECEIPT_ADEQUATE_BUDGET_SECONDS)
    assert result["status"] == "deferred"
    assert result["cell_seconds"]["est_cells"] >= RECEIPT_TIMING_DELAY_SECONDS
    assert result["cell_seconds"]["project"] >= 0


def test_receipt_refresh_reports_each_project_cell_timing():
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup
    from spendguard.manage import admission

    complete_receipt_fixture_rollup()
    with patch.object(admission, "receipt_snapshot_projects", return_value=list(RECEIPT_TIMING_PROJECTS)):
        result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
            deadline_s=RECEIPT_ADEQUATE_BUDGET_SECONDS)
    assert result["cell_seconds"]["project_tallies"] >= 0
    assert result["cell_seconds"]["project_diagnostics"] >= 0


def test_receipt_project_diagnostics_resume_completed_batches():
    from tempfile import TemporaryDirectory
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup
    from spendguard.analyze.spend_reporting import receipt_render
    from spendguard.manage import admission

    complete_receipt_fixture_rollup()
    projects = [f"diagnostic-batch-{index}" for index in range(RECEIPT_DIAGNOSTIC_TEST_PROJECT_COUNT)]
    calls = []
    interrupted = [False]
    def savings(value):
        name = value.get("diagnostic_test_project")
        if name:
            calls.append(name)
            if len(calls) == RECEIPT_DIAGNOSTIC_TEST_BATCH_SIZE + 1 and not interrupted[0]:
                interrupted[0] = True
                raise LedgerQueryDeadline(RECEIPT_ADEQUATE_BUDGET_SECONDS)
        return []
    tallies = {name: {"diagnostic_test_project": name} for name in projects}
    with TemporaryDirectory() as directory, \
            patch.object(receipt_snapshot_materializer, "_receipt_aggregate_cache_path", return_value=Path(directory) / "receipt.json"), \
            patch.object(receipt_snapshot_materializer, "RECEIPT_DIAGNOSTIC_BATCH_SIZE", RECEIPT_DIAGNOSTIC_TEST_BATCH_SIZE, create=True), \
            patch.object(receipt_snapshot_materializer, "receipt_grouped_project_tallies", return_value=tallies), \
            patch.object(admission, "receipt_snapshot_projects", return_value=projects), \
            patch.object(receipt_render, "_saved_lines", side_effect=savings):
        first = receipt_snapshot_materializer.refresh_receipt_render_snapshot(deadline_s=RECEIPT_ADEQUATE_BUDGET_SECONDS)
        second = receipt_snapshot_materializer.refresh_receipt_render_snapshot(deadline_s=RECEIPT_ADEQUATE_BUDGET_SECONDS)
    assert first["status"] == "deferred"
    assert set(second["project_diagnostics"]) == set(projects)
    assert all(calls.count(name) == 1 for name in projects[:RECEIPT_DIAGNOSTIC_TEST_BATCH_SIZE])


def test_receipt_diagnostics_scale_resumes_under_injected_clock():
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup
    from spendguard.analyze.spend_reporting import receipt_render
    from spendguard.manage import admission

    complete_receipt_fixture_rollup()
    projects = [f"clock-project-{index:05d}" for index in range(RECEIPT_DIAGNOSTIC_SCALE_PROJECT_COUNT)]
    tallies = {name: {"diagnostic_test_project": name} for name in projects}
    clock = SimpleNamespace(now=0.0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.now)
    def savings(value):
        if "diagnostic_test_project" in value:
            clock.now += RECEIPT_DIAGNOSTIC_CLOCK_STEP_SECONDS
        return []
    durations = []
    max_ticks = int(RECEIPT_DIAGNOSTIC_CLOCK_WORK_TICKS /
                    (1 - receipt_snapshot_materializer.RECEIPT_CHECKPOINT_RESERVE_FRACTION)) + 1
    with TemporaryDirectory() as directory, \
            patch.object(receipt_snapshot_materializer, "_receipt_aggregate_cache_path", return_value=Path(directory) / "receipt.json"), \
            patch.object(receipt_snapshot_materializer, "time", fake_time), \
            patch.object(receipt_snapshot_materializer, "receipt_grouped_project_tallies", return_value=tallies), \
            patch.object(admission, "receipt_snapshot_projects", return_value=projects), \
            patch.object(receipt_render, "_saved_lines", side_effect=savings):
        for _ in range(max_ticks):
            clock.now = time.monotonic() + RECEIPT_DIAGNOSTIC_CLOCK_START_MARGIN_SECONDS
            started = clock.now
            result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
                deadline_s=RECEIPT_DIAGNOSTIC_CLOCK_BUDGET_SECONDS)
            durations.append(clock.now - started)
            if "project_diagnostics" in result:
                break
    assert all(0 < duration <= RECEIPT_DIAGNOSTIC_CLOCK_BUDGET_SECONDS for duration in durations)
    assert len(result["project_diagnostics"]) == RECEIPT_DIAGNOSTIC_SCALE_PROJECT_COUNT
    assert 1 < len(durations) <= max_ticks


def test_receipt_refresh_interrupts_active_ledger_query():
    from spendguard.store.spend_search import ledger_read

    path = Path(receipt_tally._receipt_aggregate_cache_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(RECEIPT_PREVIOUS_BYTES)
    ledger_path = path.parent / RECEIPT_INTERRUPTIBLE_LEDGER_NAME
    with sqlite3.connect(ledger_path):
        pass
    started = []

    def query_until_interrupted():
        with ledger_read._ledger_read_connection(path=ledger_path) as connection:
            started.append(True)
            connection.execute("WITH RECURSIVE counter(n) AS (VALUES(1) UNION ALL "
                               "SELECT n + 1 FROM counter) SELECT sum(n) FROM counter").fetchone()

    with patch.object(receipt_snapshot_materializer, "_est_cells", side_effect=query_until_interrupted):
        result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
            deadline_s=RECEIPT_ACTIVE_QUERY_BUDGET_SECONDS)
    assert started
    assert result["status"] == "deferred"
    assert isinstance(result["cell_seconds"], dict)
    assert path.read_bytes() == RECEIPT_PREVIOUS_BYTES


def test_receipt_interrupted_project_slice_retries_smaller_without_publishing():
    from tempfile import TemporaryDirectory
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup
    from spendguard.manage import admission
    from spendguard.store.spend_search import ledger_read

    complete_receipt_fixture_rollup()
    projects = [f'slice-retry-project-{index:05d}' for index in range(RECEIPT_SLICE_RETRY_PROJECT_COUNT)]
    calls = []
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'receipt.json'
        path.write_bytes(RECEIPT_PREVIOUS_BYTES)
        ledger_path = Path(directory) / RECEIPT_INTERRUPTIBLE_LEDGER_NAME
        with sqlite3.connect(ledger_path):
            pass

        used_slice = [False]

        def record_slice(names):
            calls.append(sorted(names))
            if len(calls) == 1:
                with ledger_read._ledger_read_connection(path=ledger_path) as connection:
                    connection.execute('WITH RECURSIVE counter(n) AS (VALUES(1) UNION ALL '
                                       'SELECT n + 1 FROM counter) SELECT sum(n) FROM counter').fetchone()

        def spend_slice(windows, *, project_bounds):
            used_slice[0] = True
            lower, upper = project_bounds
            record_slice([name for name in projects if (lower is None or name >= lower)
                          and (upper is None or name < upper)])
            return {}

        def grouped_slice(names, **kwargs):
            if not used_slice[0]:
                record_slice(names)
            return {name: {} for name in names}

        with patch.object(receipt_snapshot_materializer, '_receipt_aggregate_cache_path', return_value=path), \
             patch.object(admission, 'receipt_snapshot_projects', return_value=projects), \
             patch.object(admission, 'receipt_flow_project', return_value=None), \
             patch.object(admission, 'read_receipt_project_spend_slice', side_effect=spend_slice, create=True), \
             patch.object(receipt_snapshot_materializer, '_est_cells', return_value=[]), \
             patch.object(receipt_snapshot_materializer, 'receipt_grouped_project_tallies', side_effect=grouped_slice):
            first = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
                deadline_s=RECEIPT_SLICE_RETRY_BUDGET_SECONDS)
            assert first['status'] == 'deferred'
            assert path.read_bytes() == RECEIPT_PREVIOUS_BYTES
            receipt_snapshot_materializer.refresh_receipt_render_snapshot(deadline_s=RECEIPT_ADEQUATE_BUDGET_SECONDS)
    assert len(calls) >= 2
    assert calls[1][0] == calls[0][0]
    assert len(calls[1]) < len(calls[0])


def test_receipt_refresh_adequate_budget_publishes_complete_snapshot():
    path = Path(receipt_tally._receipt_aggregate_cache_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(RECEIPT_PREVIOUS_BYTES)
    result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
        deadline_s=RECEIPT_ADEQUATE_BUDGET_SECONDS)
    assert result.get("as_of")
    assert path.read_bytes() != RECEIPT_PREVIOUS_BYTES


def test_receipt_maintenance_obeys_interval_and_passes_remaining_budget():
    from spendguard.manage.token_operations import lane_queue
    from spendguard.analyze import spend_reporting

    calls = []
    def run_receipt(name, operation):
        if name == "receipt_render_snapshot":
            return operation()
    with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
         patch.object(lane_queue, "_release_drain_lock"), \
         patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_receipt), \
         patch.object(lane_queue, "read_background_maintenance_status", return_value={"latest": {}}), \
         patch.object(spend_reporting, "refresh_receipt_render_snapshot", side_effect=lambda **kw: calls.append(kw)):
        lane_queue.run_queue_background_maintenance(deadline_at=time.monotonic() + RECEIPT_ADEQUATE_BUDGET_SECONDS)
    assert len(calls) == 1 and 0 < calls[0]["deadline_s"] <= RECEIPT_ADEQUATE_BUDGET_SECONDS
    assert calls[0]["maintenance_interval_s"] > 0
    calls.clear()
    recent = {"latest": {"receipt_render_snapshot": {"timestamp": lane_queue._iso(lane_queue._utcnow())}}}
    with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
         patch.object(lane_queue, "_release_drain_lock"), \
         patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_receipt), \
         patch.object(lane_queue, "read_background_maintenance_status", return_value=recent), \
         patch.object(spend_reporting, "refresh_receipt_render_snapshot", side_effect=lambda **kw: calls.append(kw)):
        lane_queue.run_queue_background_maintenance(deadline_at=time.monotonic() + RECEIPT_ADEQUATE_BUDGET_SECONDS)
    assert calls == []



def test_receipt_maintenance_retries_recent_deferral():
    from spendguard.manage.token_operations import lane_queue
    from spendguard.analyze import spend_reporting

    calls = []
    def run_receipt(name, operation):
        if name == "receipt_render_snapshot":
            return operation()
    recent = {"latest": {"receipt_render_snapshot": {
        "timestamp": lane_queue._iso(lane_queue._utcnow()),
        "result": {"status": "deferred", "reason": "rollup_backfill_incomplete"}}}}
    with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
         patch.object(lane_queue, "_release_drain_lock"), \
         patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_receipt), \
         patch.object(lane_queue, "read_background_maintenance_status", return_value=recent), \
         patch.object(spend_reporting, "refresh_receipt_render_snapshot", side_effect=lambda **kw: calls.append(kw)):
        lane_queue.run_queue_background_maintenance(deadline_at=time.monotonic() + RECEIPT_ADEQUATE_BUDGET_SECONDS)
    assert len(calls) == 1


def test_receipt_maintenance_records_deadline_deferral():
    from spendguard.manage.token_operations import lane_queue

    real_run = lane_queue.run_recorded_background_maintenance
    def run_receipt_only(name, operation):
        if name == "receipt_render_snapshot":
            return real_run(name, operation)
    with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
         patch.object(lane_queue, "_release_drain_lock"), \
         patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_receipt_only):
        lane_queue.run_queue_background_maintenance(deadline_at=time.monotonic() - RECEIPT_ADEQUATE_BUDGET_SECONDS)
    outcome = lane_queue.read_background_maintenance_status()["latest"]["receipt_render_snapshot"]
    assert outcome["result"]["status"] == "deferred"
    assert isinstance(outcome["result"]["cell_seconds"], dict)
    assert outcome["error"] is None


def test_receipt_publication_stages_and_syncs_before_replacement():
    from spendguard.store.configuration import config_store
    path = Path(receipt_tally._receipt_aggregate_cache_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(RECEIPT_PREVIOUS_BYTES)
    real_replace = os.replace
    real_sync = os.fsync
    events = []
    def observe_sync(fd):
        events.append("fsync")
        return real_sync(fd)
    def observe_replace(source, destination):
        if Path(destination) == path:
            assert Path(source).parent == path.parent
            assert "fsync" in events
            assert path.read_bytes() == RECEIPT_PREVIOUS_BYTES
            events.append("replace")
        return real_replace(source, destination)
    with patch.object(config_store.os, "fsync", side_effect=observe_sync), \
         patch.object(config_store.os, "replace", side_effect=observe_replace):
        result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
            deadline_s=RECEIPT_ADEQUATE_BUDGET_SECONDS)
    assert result.get("as_of")
    assert "replace" in events
    assert "fsync" in events[events.index("replace") + 1:]


if __name__ == "__main__":
    from spendguard.manage import admission
    from spendguard.store.money_ledger.ledger import SpendLedger

    SpendLedger()
    tests = (
        test_receipt_refresh_deadline_preserves_previous_snapshot,
        test_receipt_refresh_interrupted_read_preserves_previous_snapshot,
        test_receipt_refresh_reports_interrupted_cell_timing,
        test_receipt_refresh_reports_each_project_cell_timing,
        test_receipt_project_diagnostics_resume_completed_batches,
        test_receipt_diagnostics_scale_resumes_under_injected_clock,
        test_receipt_refresh_interrupts_active_ledger_query,
        test_receipt_interrupted_project_slice_retries_smaller_without_publishing,
        test_receipt_refresh_adequate_budget_publishes_complete_snapshot,
        test_receipt_maintenance_obeys_interval_and_passes_remaining_budget,
        test_receipt_maintenance_retries_recent_deferral,
        test_receipt_maintenance_records_deadline_deferral,
        test_receipt_publication_stages_and_syncs_before_replacement,
    )
    with patch.object(admission, "receipt_snapshot_closed_days_ready", return_value=True):
        for run_deadline_test in tests:
            snapshot_path = Path(receipt_tally._receipt_aggregate_cache_path())
            snapshot_path.with_name(snapshot_path.name + ".partial").unlink(missing_ok=True)
            run_deadline_test()
