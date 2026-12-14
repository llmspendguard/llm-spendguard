"""A detached delegate worker is owned by its running execution journal, not by the launcher that exits.

`_launch_detached_delegate_worker` spawns the worker from a short-lived launcher in its own session. The
lane-group record named that launcher as the owner, so once the launcher exited the orphan reaper saw a
ppid-1 session leader with a dead owner, ruled it LEAKED, and SIGTERMed a worker that was still executing
(three real jobs, 2026-12-12). The worker's real lifetime anchor is the durable execution journal, which
adopts the worker as its owner and stays running until the worker settles or the lifecycle reclaims it.
The reaper must treat that as ownership, and must still reap the worker once the journal is terminal or
names a different process.
"""
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

WORKER_OWNERSHIP_HOME = align_test_startup_home("sg-detached-worker-ownership-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from spendguard.manage.token_operations import (  # noqa: E402
    delegate_jobs, delegate_router, execution_journal, lane_orphan_provenance, mcp_orphan_inventory,
    process_group_reaper)

WORKER_OWNERSHIP_INIT_PID = lane_orphan_provenance.LANE_INIT_PID
WORKER_OWNERSHIP_SLEEP_S = 600
WORKER_OWNERSHIP_COMMAND = [sys.executable, "-c", f"import time; time.sleep({WORKER_OWNERSHIP_SLEEP_S})"]
WORKER_OWNERSHIP_LANE = delegate_router.DELEGATE_WORKER_MODULE


def worker_ownership_journal(execution_id):
    """The owning-journal contract the detached launch records: its state file and terminal states."""
    directory = execution_journal.durable_execution_payload_paths(execution_id)["result"].parent
    return {"state_path": os.fspath(directory / execution_journal.EXECUTION_STATE_FILENAME),
            "terminal_states": list(execution_journal.EXECUTION_TERMINAL_STATES)}


def worker_ownership_orphan_rows(pid):
    """The reaper's view once the launcher has exited: re-parented to init, leading its own session."""
    return {pid: {"ppid": WORKER_OWNERSHIP_INIT_PID, "sid": pid, "pgid": pid}}


def worker_ownership_verdict(pid):
    # The launcher that recorded the group has exited.
    with patch.object(lane_orphan_provenance, "classify_recorded_owner_liveness", return_value="dead"):
        return lane_orphan_provenance.classify_lane_orphan_provenance(
            pid, worker_ownership_orphan_rows(pid), {pid}, lambda _: (None, None))


def test_running_journal_owner_is_not_reaped_after_launcher_exit():
    execution_id = execution_journal.begin_durable_execution()
    worker = process_group_reaper.spawn_recorded_lane_process(
        WORKER_OWNERSHIP_COMMAND, lane=WORKER_OWNERSHIP_LANE, owning_journal=worker_ownership_journal(execution_id),
        stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    try:
        execution_journal.adopt_durable_execution_owner(execution_id, pid=worker.pid)
        verdict = worker_ownership_verdict(worker.pid)
        assert verdict[0] == "LIVE", verdict
        # Once the journal is terminal, a surviving worker is genuinely leaked and must stay reapable.
        execution_journal.terminalize_durable_execution(execution_id, "lost")
        verdict = worker_ownership_verdict(worker.pid)
        assert verdict[0] == "LEAKED", verdict
    finally:
        worker.kill()
        worker.wait()


def test_running_journal_naming_another_owner_does_not_protect_group():
    execution_id = execution_journal.begin_durable_execution()
    worker = process_group_reaper.spawn_recorded_lane_process(
        WORKER_OWNERSHIP_COMMAND, lane=WORKER_OWNERSHIP_LANE, owning_journal=worker_ownership_journal(execution_id),
        stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    try:
        # The journal is running, but its owner is this test process, not the recorded group's root.
        verdict = worker_ownership_verdict(worker.pid)
        assert verdict[0] == "LEAKED", verdict
    finally:
        worker.kill()
        worker.wait()


def test_detached_worker_launch_records_its_execution():
    job_id = delegate_jobs.create_delegate_job(
        kind="agentic", task_fingerprint=__name__, cwd=os.getcwd(), provider=None,
        intent=None, dirty_before=set())
    execution_id = delegate_jobs._delegate_job_row(job_id)["execution_id"]
    recorded = {}
    spawned = []

    def capture_spawn(command, **kwargs):
        recorded.update(kwargs)
        spawned.append(subprocess.Popen(WORKER_OWNERSHIP_COMMAND, stdin=subprocess.DEVNULL, start_new_session=True))
        return spawned[-1]

    with patch.object(process_group_reaper, "spawn_recorded_lane_process", side_effect=capture_spawn):
        delegate_router._launch_detached_delegate_worker(job_id, [], {})
    try:
        # Name only the captured keyword names: the spawn environment carries credentials.
        assert recorded.get("owning_journal") == worker_ownership_journal(execution_id), sorted(recorded)
    finally:
        for worker in spawned:
            worker.kill()
            worker.wait()


def worker_ownership_record_predating_owning_journal(pid):
    """Rewrite the group's record exactly as a launcher released before owning-journal recording wrote it."""
    from spendguard import config
    path = config.HOME / lane_orphan_provenance.LANE_PROVENANCE_DIRECTORY / f"{pid}.json"
    record = json.loads(path.read_text())
    del record["owning_journal"]
    path.write_text(json.dumps(record))


def worker_ownership_verdict_as_reaped(pid):
    """The verdict of the classifier the reap sweep actually runs by default, after the launcher exited."""
    reap_classifier = inspect.signature(
        mcp_orphan_inventory.scan_configured_mcp_orphans).parameters["lane_classifier"].default
    with patch.object(lane_orphan_provenance, "classify_recorded_owner_liveness", return_value="dead"):
        return reap_classifier(pid, worker_ownership_orphan_rows(pid), {pid})


def spawn_worker_with_record_predating_owning_journal():
    worker = process_group_reaper.spawn_recorded_lane_process(
        WORKER_OWNERSHIP_COMMAND, lane=WORKER_OWNERSHIP_LANE,
        stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    worker_ownership_record_predating_owning_journal(worker.pid)
    return worker


def test_worker_launched_before_owning_journal_recording_is_not_reaped_while_its_journal_runs():
    # A worker already running when the owning-journal field shipped has no pointer to its journal; the
    # reaper must still find the running journal that names it, by pid and start time, and spare it.
    execution_id = execution_journal.begin_durable_execution()
    worker = spawn_worker_with_record_predating_owning_journal()
    try:
        execution_journal.adopt_durable_execution_owner(execution_id, pid=worker.pid)
        verdict = worker_ownership_verdict_as_reaped(worker.pid)
        assert verdict[0] == "LIVE", verdict
        execution_journal.terminalize_durable_execution(execution_id, "lost")
        verdict = worker_ownership_verdict_as_reaped(worker.pid)
        assert verdict[0] == "LEAKED", verdict
    finally:
        worker.kill()
        worker.wait()


def test_worker_record_predating_owning_journal_with_no_journal_naming_it_stays_reapable():
    execution_journal.begin_durable_execution()
    worker = spawn_worker_with_record_predating_owning_journal()
    try:
        verdict = worker_ownership_verdict_as_reaped(worker.pid)
        assert verdict[0] == "LEAKED", verdict
    finally:
        worker.kill()
        worker.wait()


def test_record_declaring_no_owning_journal_is_not_matched_against_journals():
    # A current launcher that records no journal has said so; the store is searched only for older records.
    execution_id = execution_journal.begin_durable_execution()
    worker = process_group_reaper.spawn_recorded_lane_process(
        WORKER_OWNERSHIP_COMMAND, lane=WORKER_OWNERSHIP_LANE,
        stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    try:
        execution_journal.adopt_durable_execution_owner(execution_id, pid=worker.pid)
        verdict = worker_ownership_verdict_as_reaped(worker.pid)
        assert verdict[0] == "LEAKED", verdict
    finally:
        execution_journal.terminalize_durable_execution(execution_id, "lost")
        worker.kill()
        worker.wait()


def test_unreadable_journal_store_leaves_record_predating_owning_journal_undetermined(tmp_path):
    unreadable = tmp_path / "unreadable-execution"
    unreadable.mkdir()
    (unreadable / execution_journal.EXECUTION_STATE_FILENAME).write_text("{not json")
    worker = spawn_worker_with_record_predating_owning_journal()
    try:
        with patch.dict(os.environ, {"SPENDGUARD_EXECUTION_STORE": os.fspath(tmp_path)}):
            verdict = worker_ownership_verdict_as_reaped(worker.pid)
        assert verdict[0] == "UNDETERMINED", verdict
    finally:
        worker.kill()
        worker.wait()


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    sys.exit(run_pytest_style(globals()))
