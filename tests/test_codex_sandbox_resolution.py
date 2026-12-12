"""Offline verification of the Codex app-server's resolved sandbox policy."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-sandbox-resolution-")
import os
from pathlib import Path
from unittest.mock import patch

from spendguard import codex_daemon, config
from spendguard.generate.execution import codex_exec

SANDBOX_FIXTURE_SERVER = Path(__file__).with_name("fake_codex_app_server.py").resolve()
SANDBOX_FIXTURE_WORKSPACE = Path(__file__).resolve().parent
SANDBOX_FIXTURE_ROOT = str(SANDBOX_FIXTURE_WORKSPACE)
SANDBOX_FIXTURE_INHERITED_MODE = "workspace-write"
SANDBOX_FIXTURE_PROMPT = "sandbox policy fixture"
SANDBOX_FIXTURE_CONFIGURED_MODE = "read-only"


def sandbox_resolution_inherited_thread_guard():
    with patch.dict(os.environ, {"SPENDGUARD_CODEX_BIN": str(SANDBOX_FIXTURE_SERVER)}):
        os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
        worker = codex_daemon._CodexDaemon()
        try:
            result = worker.run_warm(SANDBOX_FIXTURE_PROMPT, sandbox=None, cwd=SANDBOX_FIXTURE_WORKSPACE)
            assert result["error"] is None, result
            assert result["sandbox"] == SANDBOX_FIXTURE_INHERITED_MODE, result
            assert result["sandbox_policy"]["networkAccess"] is True, result
            assert result["sandbox_policy"]["writableRoots"] == [SANDBOX_FIXTURE_ROOT], result
            failure = worker.run_warm("fail", sandbox=None, cwd=SANDBOX_FIXTURE_WORKSPACE)
            assert failure["error"] and failure["sandbox_policy"] == result["sandbox_policy"], failure
        finally:
            worker.shutdown()


def sandbox_resolution_explicit_policy_guard():
    policy = {"type": "workspaceWrite", "networkAccess": True, "writableRoots": [SANDBOX_FIXTURE_ROOT]}
    receipt, error = codex_daemon._verified_codex_thread_policy({"sandbox": policy}, SANDBOX_FIXTURE_INHERITED_MODE)
    assert error is None and receipt["sandbox_policy"] == policy, (receipt, error)
    _, error = codex_daemon._verified_codex_thread_policy({"sandbox": policy}, config.CODEX_READ_ONLY_SANDBOX_MODE)
    assert error, "conflicting explicit policy was accepted"
    _, error = codex_daemon._verified_codex_thread_policy({}, None)
    assert error, "missing reported policy was accepted"


def sandbox_resolution_reviewed_delegate_guard():
    settings = {"sandbox_mode": SANDBOX_FIXTURE_CONFIGURED_MODE,
                "sandbox_workspace_write": {"writable_roots": [SANDBOX_FIXTURE_ROOT],
                                            "network_access": True}}
    with patch.object(codex_daemon, "_CodexDaemon") as daemon_class:
        daemon = daemon_class.return_value
        daemon.read_codex_effective_config.return_value = settings
        with patch.object(codex_exec, "_run_agentic_codex_exec_inner", return_value={"text": "ok"}):
            result = codex_exec._run_agentic_codex_exec(SANDBOX_FIXTURE_PROMPT, cwd=SANDBOX_FIXTURE_WORKSPACE)
        daemon.read_codex_effective_config.assert_called_once_with(SANDBOX_FIXTURE_WORKSPACE)
        daemon.shutdown.assert_called_once()
    assert result["sandbox_policy"]["writableRoots"] == [SANDBOX_FIXTURE_ROOT], result
    assert result["sandbox_policy"]["networkAccess"] is True, result
    assert result["sandbox_divergence"] == {
        "configured_mode": SANDBOX_FIXTURE_CONFIGURED_MODE,
        "effective_mode": SANDBOX_FIXTURE_INHERITED_MODE,
        "reason": "reviewed approval implies workspace-write",
    }, result


if __name__ == "__main__":
    sandbox_resolution_inherited_thread_guard()
    sandbox_resolution_explicit_policy_guard()
    sandbox_resolution_reviewed_delegate_guard()
    print("PASS sandbox resolution and policy reporting")
