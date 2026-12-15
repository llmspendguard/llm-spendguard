"""The delegate journal retains timeout and direct-process evidence without claiming completeness."""
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from spendguard.manage.token_operations import delegate_router, execution_journal

DELEGATE_TEST_TIMEOUT_S = 13.5


def check_delegate_journal_recorded_process_evidence():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        execution_id = "journal"
        directory = root / execution_id
        directory.mkdir()
        (directory / execution_journal.EXECUTION_LOCK_FILENAME).touch()
        (directory / execution_journal.EXECUTION_STATE_FILENAME).write_text(json.dumps({
            "execution_id": execution_id, "state": "running", "owner_pid": os.getpid(),
        }))
        with execution_journal.durable_execution_scope(execution_id, root=root):
            execution_journal.record_delegate_effective_timeout(execution_id, DELEGATE_TEST_TIMEOUT_S)
            execution_journal.bind_durable_execution_child(execution_id, os.getpid())
            with patch("psutil.Process") as process:
                process.return_value.create_time.return_value = 4.0
                execution_journal.bind_durable_execution_child(execution_id, os.getpid())
        state = json.loads((directory / execution_journal.EXECUTION_STATE_FILENAME).read_text())
        assert state["effective_timeout_s"] == DELEGATE_TEST_TIMEOUT_S
        assert len(state["direct_child_identities"]) == 2
        assert state["direct_child_identities"][1]["birth"] == 4.0
        assert state["process_identity_coverage"] == "incomplete"


def check_delegate_timeout_override_recording():
    with tempfile.TemporaryDirectory() as workspace, \
            patch.object(delegate_router.lane_registry, "lane_spec", return_value={
                "exec": "codex_exec", "agentic": True}), \
            patch.object(delegate_router.importlib, "import_module"), \
            patch.object(delegate_router, "_invoke_recoverable_delegate") as invoke:
        delegate_router._route_agentic("fixture", "task", None, DELEGATE_TEST_TIMEOUT_S, workspace)
        assert invoke.call_args.kwargs["effective_timeout"] == DELEGATE_TEST_TIMEOUT_S


if __name__ == "__main__":
    check_delegate_journal_recorded_process_evidence()
    check_delegate_timeout_override_recording()
    print("delegate journal process evidence: PASS")
