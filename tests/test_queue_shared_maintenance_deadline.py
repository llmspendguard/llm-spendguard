"""The queue owner passes one deadline to its maintenance work."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from spendguard.manage.token_operations import lane_queue

SHARED_TICK_SECONDS = 1.0
BOUNDED_UNIT_SECONDS = 0.25


def test_queue_defers_all_steps_after_the_first_unit_spends_deadline():
    clock = SimpleNamespace(now=0.0)
    deadline = SHARED_TICK_SECONDS
    executed = []

    def consume_budget(**_kwargs):
        clock.now = deadline + BOUNDED_UNIT_SECONDS
        executed.append("ledger_space")

    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)), \
            patch.object(lane_queue, "time", SimpleNamespace(monotonic=lambda: clock.now)), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "maintain_ledger_space_report", side_effect=consume_budget), \
            patch.object(lane_queue, "maintain_retired_ledger_storage", return_value={}) as ledger_work, \
            patch("spendguard.platform.run_scheduled_home_reclaim", return_value={}) as reclaim, \
            patch.object(lane_queue, "run_archive_index_maintenance_batches", return_value={}), \
            patch("spendguard.manage.admission.retain_verified_full_snapshots", return_value={}), \
            patch("spendguard.analyze.spend_reporting.refresh_receipt_render_snapshot", return_value={}):
        assert not lane_queue.run_queue_background_maintenance(deadline_at=deadline)
        latest = lane_queue.read_background_maintenance_status()["latest"]
    assert executed == ["ledger_space"]
    ledger_work.assert_not_called()
    reclaim.assert_not_called()
    for name in ("ledger", "receipt_render_snapshot", "home_reclaim", "full_snapshot_retention",
                 "delegate_archive_index_backfill", "true_down_restore_index_backfill",
                 "gate_audit_index_backfill", "legacy_submission_archive_index", "queue_archive_index_backfill"):
        assert latest[name]["result"]["status"] == "deferred", (name, latest.get(name))
    assert clock.now <= deadline + BOUNDED_UNIT_SECONDS


def test_archive_batches_receive_the_shared_tick_deadline():
    clock = SimpleNamespace(now=0.0)
    tick_deadline = SHARED_TICK_SECONDS
    deadlines = []
    with patch.object(lane_queue, "time", SimpleNamespace(monotonic=lambda: clock.now)), \
            patch.object(lane_queue, "read_background_maintenance_status", return_value={"latest": {}}):
        result = lane_queue.run_archive_index_maintenance_batches(
            lambda deadline: deadlines.append(deadline) or {"complete": True},
            budget_seconds=SHARED_TICK_SECONDS * 2, deadline_at=tick_deadline, pass_deadline=True)
    assert result["complete"]
    assert deadlines == [tick_deadline]


def test_scheduled_reclaim_receives_shared_tick_deadline():
    tick_deadline = SHARED_TICK_SECONDS

    def run_reclaim_step(name, operation):
        if name == "home_reclaim":
            operation()

    with patch.object(lane_queue, "time", SimpleNamespace(monotonic=lambda: 0.0)), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "maintain_ledger_space_report"), \
            patch.object(lane_queue, "read_background_maintenance_status", return_value={"latest": {}}), \
            patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_reclaim_step), \
            patch("spendguard.platform.run_scheduled_home_reclaim", return_value={}) as reclaim:
        assert not lane_queue.run_queue_background_maintenance(deadline_at=tick_deadline)
    reclaim.assert_called_once_with(deadline_at=tick_deadline)


def test_ledger_maintenance_stops_between_batches_at_shared_deadline():
    clock = SimpleNamespace(now=0.0)
    connection = MagicMock(in_transaction=False)
    operations = []

    def first_batch(_connection):
        operations.append("journal")
        clock.now = SHARED_TICK_SECONDS + BOUNDED_UNIT_SECONDS
        return 1

    with tempfile.TemporaryDirectory() as directory, \
            patch.object(lane_queue, "time", SimpleNamespace(monotonic=lambda: clock.now)), \
            patch.object(lane_queue.config, "db_path", return_value=Path(directory)), \
            patch.object(lane_queue.config, "open_ledger_maintenance_connection", return_value=connection), \
            patch("spendguard.store.money_ledger.drain_retired_rollup_journal_batch", side_effect=first_batch), \
            patch("spendguard.store.call_corpus.migrate_retained_content_batch") as content, \
            patch("spendguard.store.call_corpus.backfill_call_io_metadata_batch") as metadata, \
            patch.object(lane_queue, "record_background_maintenance_outcome") as record:
        lane_queue.maintain_retired_ledger_storage(deadline_at=SHARED_TICK_SECONDS)
    assert operations == ["journal"]
    content.assert_not_called()
    metadata.assert_not_called()
    outcomes = {call.args[0]: call.args[1] for call in record.call_args_list}
    assert outcomes["retained_call_content"]["status"] == "deferred"
    assert outcomes["call_io_metadata"]["status"] == "deferred"
    assert clock.now <= SHARED_TICK_SECONDS + BOUNDED_UNIT_SECONDS


if __name__ == "__main__":
    test_queue_defers_all_steps_after_the_first_unit_spends_deadline()
    test_archive_batches_receive_the_shared_tick_deadline()
    test_scheduled_reclaim_receives_shared_tick_deadline()
    test_ledger_maintenance_stops_between_batches_at_shared_deadline()
