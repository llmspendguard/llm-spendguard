"""Queue maintenance lock mechanism failures reach the operator CLI exit."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import contextlib
import errno
import fcntl
import io
import json
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import patch

from spendguard.interface.cli import manage_lane_queue_cli
from spendguard.manage.token_operations import lane_queue
from spendguard.manage import admission
from spendguard.manage.admission.true_down_restore_point_index import maintain_true_down_restore_index_batch
from spendguard.platform import home_reclaim
from spendguard.platform.home_reclaim_path_safety import RECLAIM_LEDGER_RESTORE_POINTS_DIRECTORY
from spendguard.store import money_ledger

LOCK_FAILURE_REASON = "nested maintenance lock mechanism failure"
QUEUE_ARCHIVE_STEP = "queue_archive_index_backfill"
TRUE_DOWN_STEP = "true_down_restore_index_backfill"
GATE_AUDIT_STEP = "gate_audit_index_backfill"
HOME_RECLAIM_STEP = "home_reclaim"
TEST_GATE_LOG_FILENAME = "gate.log"


def assert_nested_maintenance_lock_cli_failure(target_step):
    """Execute one real maintenance operation with flock failing at its acquisition."""
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        (home / RECLAIM_LEDGER_RESTORE_POINTS_DIRECTORY).mkdir()
        output = io.StringIO()

        def selected_operation(name, operation, **_kwargs):
            return operation() if name == target_step else {}

        def configured_tick(name, default):
            return float("inf") if name == "maintenance_tick_budget_seconds" else default

        with contextlib.ExitStack() as stack:
            reporting = types.ModuleType("spendguard.analyze.spend_reporting")
            reporting.refresh_receipt_render_snapshot = lambda **_: None
            stack.enter_context(patch.dict(sys.modules, {reporting.__name__: reporting}))
            stack.enter_context(patch.dict(admission.__dict__, {
                "retain_verified_full_snapshots": lambda **_: None,
                "maintain_true_down_restore_index_batch": maintain_true_down_restore_index_batch,
            }))
            stack.enter_context(patch.dict(money_ledger.__dict__, {"maintain_closed_day_rollups": lambda *_, **__: None}))
            for target, value in (
                ("spendguard.store.configuration.home_dir", home),
                ("spendguard.store.configuration.active_spendguard_home", home),
                ("spendguard.platform.home_reclaim.active_spendguard_home", home),
            ):
                stack.enter_context(patch(target, return_value=value))
            stack.enter_context(patch.object(lane_queue.config, "HOME", home))
            stack.enter_context(patch("spendguard.store.configuration.LOG", home / TEST_GATE_LOG_FILENAME))
            stack.enter_context(patch.object(lane_queue, "_qcfg", side_effect=configured_tick))
            stack.enter_context(patch.object(lane_queue, "queue_management_plan", return_value={"ready_pending": 0}))
            stack.enter_context(patch.object(lane_queue, "_overloaded", return_value=False))
            stack.enter_context(patch.object(lane_queue, "_acquire_drain_lock", return_value=1))
            stack.enter_context(patch.object(lane_queue, "_release_drain_lock"))
            stack.enter_context(patch.object(lane_queue, "_acquire_queue_file_lock", return_value=None))
            stack.enter_context(patch.object(lane_queue, "read_background_maintenance_status", return_value={"latest": {}}))
            stack.enter_context(patch.object(lane_queue, "record_background_maintenance_outcome"))
            stack.enter_context(patch.object(lane_queue, "maintain_ledger_space_report"))
            stack.enter_context(patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=selected_operation))
            stack.enter_context(patch.object(lane_queue, "run_archive_index_maintenance_batches", side_effect=lambda operation, **_: operation()))
            stack.enter_context(patch.object(lane_queue, "reclaim_expired_leases", return_value={}))
            stack.enter_context(patch.object(lane_queue, "purge", return_value={}))
            stack.enter_context(patch.object(lane_queue, "queue_depth", return_value={}))
            flock = stack.enter_context(patch.object(fcntl, "flock", side_effect=OSError(errno.ENOLCK, LOCK_FAILURE_REASON)))
            stack.enter_context(contextlib.redirect_stdout(output))
            result = manage_lane_queue_cli(["--execute", "--no-process", "--json"])
        assert flock.call_count == 1, output.getvalue()
        assert result != 0
        errors = json.loads(output.getvalue())["maintenance_errors"]
        assert any(LOCK_FAILURE_REASON in error["message"] for error in errors), errors


def test_queue_archive_lock_mechanism_failure_exits_nonzero():
    assert_nested_maintenance_lock_cli_failure(QUEUE_ARCHIVE_STEP)


def test_true_down_lock_mechanism_failure_exits_nonzero():
    assert_nested_maintenance_lock_cli_failure(TRUE_DOWN_STEP)


def test_gate_audit_lock_mechanism_failure_exits_nonzero():
    assert_nested_maintenance_lock_cli_failure(GATE_AUDIT_STEP)


def test_home_reclaim_lock_mechanism_failure_exits_nonzero():
    assert_nested_maintenance_lock_cli_failure(HOME_RECLAIM_STEP)


def test_scheduled_reclaim_contention_defers_and_manual_refuses():
    with tempfile.TemporaryDirectory() as directory, \
            patch.object(fcntl, "flock", side_effect=BlockingIOError(errno.EAGAIN, "reclaim lock held")):
        result = home_reclaim.run_scheduled_home_reclaim(home=Path(directory))
        assert result["status"] == "deferred"
        try:
            home_reclaim.reclaim_home_artifacts(home=directory)
        except home_reclaim.HomeReclaimRefusal:
            pass
        else:
            raise AssertionError("manual reclaim must refuse concurrent runs")


if __name__ == "__main__":

    test_queue_archive_lock_mechanism_failure_exits_nonzero()
    test_true_down_lock_mechanism_failure_exits_nonzero()
    test_gate_audit_lock_mechanism_failure_exits_nonzero()
    test_home_reclaim_lock_mechanism_failure_exits_nonzero()
    test_scheduled_reclaim_contention_defers_and_manual_refuses()
