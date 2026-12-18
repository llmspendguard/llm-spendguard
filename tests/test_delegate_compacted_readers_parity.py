"""Compacted records preserve delegate status, result, journal and provenance reads."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-delegate-compacted-readers-")

import json
import os
from pathlib import Path
import shutil
import sqlite3
import tarfile
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.manage.token_operations import (
    delegate_jobs, delegate_phase_evidence, delegate_worktrees, execution_journal, lane_orphan_provenance,
)
from spendguard.manage.token_operations.delegate_execution_record_store import (
    delegate_record_archive_path, ensure_verified_delegate_record_archive,
)
from spendguard.platform.home_reclaim_exclusive_rename import reclaim_rename_without_replacement


def verify_compacted_delegate_reader_parity():
    with TemporaryDirectory() as scratch, patch.dict(os.environ, {"SPENDGUARD_EXECUTION_STORE": scratch}):
        root = Path(scratch)
        execution_id = "reader-parity"
        directory = root / execution_id
        directory.mkdir()
        (directory / execution_journal.EXECUTION_LOCK_FILENAME).touch()
        (directory / execution_journal.EXECUTION_STATE_FILENAME).write_text(json.dumps({
            "execution_id": execution_id, "state": "running", "exit_code": None, "owner_pid": os.getpid(),
        }))
        for name in execution_journal.EXECUTION_PAYLOAD_FILENAMES.values():
            (directory / name).touch()
        execution_journal.terminalize_durable_execution(
            execution_id, "success", root=root, result="complete result", exit_code=0,
            stdout=json.dumps({"method": "turn/started", "params": {"threadId": "thread"}, "emittedAtMs": 1}) + "\n")
        (directory / "worktree.json").write_text(json.dumps({"retained": False, "path": scratch}))
        (directory / "stdout.txt.phases.json").write_text(json.dumps({"spawn_ms": 7}))
        row = {"job_id": "job", "execution_id": execution_id, "state": "done", "provider": "codex",
               "codex_thread_id": "thread", "dirty_before": "[]", "result_payload": json.dumps({"result": "complete"}),
               "updated_ts": "", "terminal_reason": None, "error": None}
        sidecar = directory / delegate_worktrees.DELEGATE_WORKTREE_METADATA_FILENAME
        envelope = directory / execution_journal.EXECUTION_PAYLOAD_FILENAMES["envelope"]
        original_sidecar = sidecar.read_text()
        for contents in (None, "{malformed", original_sidecar):
            if contents is None:
                sidecar.unlink(missing_ok=True)
            else:
                sidecar.write_text(contents)
            for reader in (lambda: delegate_worktrees.read_delegate_worktree_details(envelope),
                           lambda: delegate_jobs._delegate_job_workspace_details(row)):
                try:
                    value = reader()
                except json.JSONDecodeError:
                    assert contents == "{malformed"
                else:
                    assert value == ({} if contents is None else {"worktree": json.loads(original_sidecar)})
        sidecar.write_text(original_sidecar)
        owner = {"root_pid": 42, "root_start_time": 3, "owning_journal": {
            "state_path": str(directory / execution_journal.EXECUTION_STATE_FILENAME),
            "terminal_states": execution_journal.EXECUTION_TERMINAL_STATES}}
        store = {"root": root, "state_filename": execution_journal.EXECUTION_STATE_FILENAME,
                 "terminal_states": execution_journal.EXECUTION_TERMINAL_STATES}
        def snapshot_compacted_readers():
            return (execution_journal.recover_durable_execution(execution_id, root=root),
                    delegate_jobs.read_delegate_job("job"), delegate_jobs.read_delegate_job_result("job"),
                    delegate_phase_evidence.summarize_delegate_phase_evidence(directory / "stdout.txt", "thread"),
                    lane_orphan_provenance.read_lane_group_journal_ownership(owner),
                    lane_orphan_provenance.read_lane_group_journal_store_ownership(owner, store))
        with patch.object(delegate_jobs, "_delegate_job_row", return_value=row):
            before = snapshot_compacted_readers()
            ensure_verified_delegate_record_archive(directory, delegate_record_archive_path(directory),
                                                    rename_without_replacement=reclaim_rename_without_replacement)
            shutil.rmtree(directory)
            with patch.object(tarfile, "open", wraps=tarfile.open) as opened:
                execution_journal.recover_durable_execution(execution_id, root=root)
            assert opened.call_count == 1
            assert snapshot_compacted_readers() == before
        delegate_record_archive_path(directory).write_bytes(b"invalid archive")
        assert lane_orphan_provenance.read_lane_group_journal_ownership(owner) == lane_orphan_provenance.LANE_JOURNAL_NOT_OWNED
        assert lane_orphan_provenance.read_lane_group_journal_store_ownership(owner, store) == lane_orphan_provenance.LANE_JOURNAL_NOT_OWNED


def verify_compacted_torn_phase_evidence():
    with TemporaryDirectory() as scratch:
        directory = Path(scratch) / "execution"
        directory.mkdir()
        stdout = directory / "stdout.txt"
        stdout.write_bytes(b'{}\n\xe2')
        stdout.with_name(stdout.name + delegate_phase_evidence.DELEGATE_PHASE_SIDECAR_SUFFIX).write_text("{")
        ensure_verified_delegate_record_archive(directory, delegate_record_archive_path(directory),
                                                rename_without_replacement=reclaim_rename_without_replacement)
        shutil.rmtree(directory)
        result = delegate_phase_evidence.summarize_delegate_phase_evidence(stdout, "thread")
        assert result["phase_sidecar_error"]["exception"] == "JSONDecodeError"
        assert result["malformed_event_lines"] == 1


def verify_compacted_lost_job_recovery_parity():
    with TemporaryDirectory() as scratch, patch.dict(os.environ, {"SPENDGUARD_EXECUTION_STORE": scratch}):
        root = Path(scratch)
        execution_id = "lost-parity"
        directory = root / execution_id
        directory.mkdir()
        (directory / execution_journal.EXECUTION_LOCK_FILENAME).touch()
        (directory / execution_journal.EXECUTION_STATE_FILENAME).write_text(json.dumps({
            "execution_id": execution_id, "state": "running", "exit_code": None, "owner_pid": os.getpid(),
        }))
        for name in execution_journal.EXECUTION_PAYLOAD_FILENAMES.values():
            (directory / name).touch()
        execution_journal.terminalize_durable_execution(execution_id, "lost", root=root)
        row = {"job_id": "job", "execution_id": execution_id, "state": "lost", "provider": "fixture"}
        database = sqlite3.connect(":memory:")
        database.execute("CREATE TABLE delegate_jobs (job_id TEXT, state TEXT)")
        database.execute("INSERT INTO delegate_jobs VALUES (?, ?)", (row["job_id"], row["state"]))
        with (patch.object(delegate_jobs, "_delegate_job_row", return_value=row),
              patch.object(delegate_jobs, "_open_delegate_jobs_connection", return_value=database)):
            before = delegate_jobs.recover_delegate_job_execution("job")
            ensure_verified_delegate_record_archive(directory, delegate_record_archive_path(directory),
                                                    rename_without_replacement=reclaim_rename_without_replacement)
            shutil.rmtree(directory)
            assert delegate_jobs.recover_delegate_job_execution("job") == before
        database.close()


if __name__ == "__main__":
    verify_compacted_delegate_reader_parity()
    verify_compacted_lost_job_recovery_parity()
    verify_compacted_torn_phase_evidence()
    print("compacted delegate reader parity passed")
