"""A proven current HTTP consumer is not restarted; unknown state still is."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-http-restart-target-")
from unittest.mock import patch
from spendguard import distribution_daemon as daemon
from spendguard.platform import manifest

HTTP_TARGET_PID = 322
HTTP_TARGET_START = 100.0
HTTP_TARGET_VERSION = "fixture-version"
HTTP_TARGET_SHA = "fixture-sha"
HTTP_TARGET_PYTHON = "/fixture/venv/bin/python"
HTTP_TARGET_ENDPOINT = "http://fixture.invalid/mcp"
HTTP_TARGET_NS_PER_SECOND = 1_000_000_000
HTTP_TARGET_TIME_OFFSET = 1


def exercise_distribution_restart_target_http():
    target = {"version": HTTP_TARGET_VERSION, "sha": HTTP_TARGET_SHA}
    consumer = {"pid": HTTP_TARGET_PID, "pid_create_time": HTTP_TARGET_START,
                "python_executable": HTTP_TARGET_PYTHON, "supervision_ref": daemon.MCP_HTTP_LAUNCHD_LABEL}
    proof = {"surface": HTTP_TARGET_ENDPOINT, "kind": "daemon", "on_version": True,
             "healthy": True, "fd_ok": True, "straggler_reason": None, "evidence": {}}
    with patch.object(daemon.fleet, "running_consumers", return_value=[consumer]), \
         patch.object(daemon, "prove_distribution_mcp_daemon", return_value=proof) as prove, \
         patch.object(manifest, "interpreter_distribution_metadata_change_time", create=True, return_value=int((HTTP_TARGET_START - HTTP_TARGET_TIME_OFFSET) * HTTP_TARGET_NS_PER_SECOND)) as modified, \
         patch.object(daemon, "restart_and_verify_live_mcp", return_value={"verified": True}) as restart:
        row = daemon.attest_distribution_daemons(target, settings={"mcp_endpoint": HTTP_TARGET_ENDPOINT})[0]
        assert row["action_taken"] == "already-on-target"
        restart.assert_not_called()
        modified.return_value = int((HTTP_TARGET_START + HTTP_TARGET_TIME_OFFSET) * HTTP_TARGET_NS_PER_SECOND)
        assert daemon.attest_distribution_daemons(target, settings={"mcp_endpoint": HTTP_TARGET_ENDPOINT})[0]["action_taken"] == "restart-verified"
        restart.reset_mock()
        modified.return_value = None
        daemon.attest_distribution_daemons(target, settings={"mcp_endpoint": HTTP_TARGET_ENDPOINT})
        restart.assert_called_once()
        restart.reset_mock()
        modified.return_value = int((HTTP_TARGET_START - HTTP_TARGET_TIME_OFFSET) * HTTP_TARGET_NS_PER_SECOND)
        prove.return_value = {**proof, "on_version": False}
        daemon.attest_distribution_daemons(target, settings={"mcp_endpoint": HTTP_TARGET_ENDPOINT})
        restart.assert_called_once()


if __name__ == "__main__":
    exercise_distribution_restart_target_http()
