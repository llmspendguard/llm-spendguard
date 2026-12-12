"""The daemon's own ledger identity must govern the capstone descriptor proof."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-daemon-ledger-binding-")
import contextlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from spendguard import distribution, distribution_daemon, gate, mcp_fd_lifecycle, mcp_server

LEDGER_BINDING_PID = 812
LEDGER_BINDING_VERSION = "ledger-binding-current"
LEDGER_BINDING_SHA = "ledger-binding-green"
LEDGER_BINDING_ENDPOINT = "http://ledger-binding.invalid/mcp"
LEDGER_BINDING_FD = 11
LEDGER_BINDING_COUNT = 4
LEDGER_BINDING_LIMIT = 100
LEDGER_BINDING_FRACTION = 0.75
LEDGER_BINDING_POLL = 1.0


def exercise_distribution_foreign_home_ledger_binding():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        checker_ledger = root / "checker" / "spend.db"
        daemon_ledger = root / "daemon" / "spend.db"
        target = {"version": LEDGER_BINDING_VERSION, "sha": LEDGER_BINDING_SHA}
        status = {"pid": LEDGER_BINDING_PID, "imported_version": LEDGER_BINDING_VERSION,
                  "metadata_version": LEDGER_BINDING_VERSION, "ledger_path": str(daemon_ledger), "live_managed_connections": 0, "transient_raw_ledger_connections": 0, "ledger_connection_high_water": 0,
                  "gate_enforcing": True, "descriptor_soft_limit": LEDGER_BINDING_LIMIT,
                  "served": {"sha": LEDGER_BINDING_SHA, "dirty": False}}
        with patch.object(distribution.release, "release_status", return_value={}), patch.object(
                mcp_fd_lifecycle.config, "db_path", return_value=str(daemon_ledger)):
            assert mcp_server._tool_version({})["ledger_path"] == str(daemon_ledger.resolve())
            with patch.object(mcp_fd_lifecycle.config, "disabled", return_value=True), \
                 patch.object(gate, "_enforcement_armed", return_value=True):
                assert mcp_server._tool_version({})["gate_enforcing"] is False
            with patch.object(mcp_fd_lifecycle.config, "disabled", return_value=False), \
                 patch.object(gate, "_enforcement_armed", return_value=False):
                assert mcp_server._tool_version({})["gate_enforcing"] is False
        consumer = {"pid": LEDGER_BINDING_PID,
                    "supervision_ref": distribution_daemon.MCP_HTTP_LAUNCHD_LABEL}
        files = [SimpleNamespace(path=str(daemon_ledger), fd=LEDGER_BINDING_FD),
                 SimpleNamespace(path=str(daemon_ledger), fd=LEDGER_BINDING_FD + 1)]
        process = SimpleNamespace(open_files=lambda: files, num_fds=lambda: LEDGER_BINDING_COUNT)

        def answer_ledger_binding_rpc(endpoint, method, params, timeout):
            assert endpoint == LEDGER_BINDING_ENDPOINT
            if method == "initialize":
                return {"serverInfo": {"version": LEDGER_BINDING_VERSION}}
            return {"structuredContent": status}

        with contextlib.ExitStack() as stack:
            for owner, name, value in (
                (distribution, "resolve_distribution_target", target),
                (distribution.setup, "discover_distribution_interpreters", {"interpreters": [], "gaps": []}),
                (distribution.consumer_audit, "audit_consumer_workspaces", {"consumers": [], "pruned_at_depth": []}),
                (distribution, "attest_distribution_host", distribution.distribution_surface_row("host", "host", True, True)),
                (distribution, "attest_distribution_api_consumers", []),
                (distribution.fleet, "running_consumers", [consumer]),
                (distribution.fleet, "_classify_fleet_pid_identity", distribution.fleet._FLEET_PID_VERIFIED_LIVE),
                (mcp_fd_lifecycle.psutil, "Process", process),
                (mcp_fd_lifecycle.config, "db_path", str(checker_ledger)),
                (mcp_fd_lifecycle, "mcp_descriptor_policy", (LEDGER_BINDING_LIMIT, LEDGER_BINDING_FRACTION, LEDGER_BINDING_POLL)),
                (distribution_daemon, "distribution_daemon_settings", {"mcp_endpoint": LEDGER_BINDING_ENDPOINT, "probe_timeout_s": LEDGER_BINDING_POLL}),
            ):
                stack.enter_context(patch.object(owner, name, return_value=value))
            stack.enter_context(patch.object(distribution_daemon, "request_distribution_mcp_rpc", side_effect=answer_ledger_binding_rpc))

            def assert_foreign_home_ledger_is_red():
                result = distribution.distribute_fleet(check=True, settings={})
                named = f"mcp-process:{LEDGER_BINDING_PID}"
                assert result["exit_code"] != 0 and named in result["summary"]["stragglers"], result
                row = next(row for row in result["surfaces"] if row["surface"] == named)
                assert row["fd_ok"] is False and row["straggler_reason"], row
                return result

            assert_foreign_home_ledger_is_red()
            original = mcp_fd_lifecycle.attest_mcp_process_descriptors

            def restore_checker_default_ledger(pid, ledger_path=None, soft_limit=None, connection_counts_reader=None):
                return original(pid, ledger_path=str(checker_ledger), soft_limit=soft_limit, connection_counts_reader=connection_counts_reader)

            with patch.object(mcp_fd_lifecycle, "attest_mcp_process_descriptors", side_effect=restore_checker_default_ledger):
                try:
                    assert_foreign_home_ledger_is_red()
                except AssertionError:
                    pass
                else:
                    raise AssertionError("checker-home regression survived the known-leak assertion")
            files.clear()
            result = distribution.distribute_fleet(check=True, settings={})
            assert result["exit_code"] == 0 and result["summary"]["stragglers"] == [], result
            for unproven_gate in (False, None, "true"):
                status["gate_enforcing"] = unproven_gate
                result = distribution.distribute_fleet(check=True, settings={})
                assert result["exit_code"] != 0, result
                assert f"mcp-process:{LEDGER_BINDING_PID}" in result["summary"]["stragglers"], result
            status["gate_enforcing"] = True
            del status["ledger_path"]
            assert_foreign_home_ledger_is_red()
    print("OK foreign-home ledger leak named and nonzero; checker-home mutant red; clean fixture green; missing binding closed")


exercise_distribution_foreign_home_ledger_binding()
