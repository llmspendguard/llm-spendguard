"""Offline red-to-green MCP process proofs, including deliberate check removal."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-daemon-")
import ast
import copy
import inspect
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from _private_module_time import private_module_time

from spendguard import distribution_daemon as daemon
from spendguard import mcp_fd_lifecycle as lifecycle
from spendguard import mcp_server

DAEMON_FIXTURE_PID = 217
DAEMON_FIXTURE_CREATED = 101.0
DAEMON_FIXTURE_VERSION = "fixture-current"
DAEMON_FIXTURE_OLD_VERSION = "fixture-old"
DAEMON_FIXTURE_SHA = "fixture-current-sha"
DAEMON_FIXTURE_OLD_SHA = "fixture-old-sha"
DAEMON_FIXTURE_ENDPOINT = "http://fixture.invalid/mcp"
DAEMON_FIXTURE_SOFT_LIMIT = 100
DAEMON_FIXTURE_FRACTION = 0.75
DAEMON_FIXTURE_DESCRIPTOR_COUNT = 4
DAEMON_FIXTURE_FD = 7
DAEMON_FIXTURE_LEDGER_PATH = "/fixture/daemon/spend.db"
DAEMON_FIXTURE_LISTENER_DELAY_POLLS = 2
DAEMON_FIXTURE_ABSENT_WINDOW_POLLS = 2
DAEMON_FIXTURE_CLOCK_START_S = 0.0


def build_distribution_daemon_check_mutant(axis):
    """Remove the relevant production check from its complete AST, without editing source."""
    tree = ast.parse(inspect.getsource(daemon.prove_distribution_mcp_daemon))
    class DistributionDaemonCheckRemoval(ast.NodeTransformer):
        def visit_Assign(self, node):
            self.generic_visit(node)
            if axis in ("sha", "version", "metadata", "dirty", "fd"):
                field = "fd_ok" if axis == "fd" else "on_version"
                if any(isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant)
                       and target.slice.value == field for target in node.targets):
                    node.value = ast.Constant(value=True)
            if axis == "gate" and any(isinstance(target, ast.Name) and target.id == "gate_enforcing"
                                      for target in node.targets):
                node.value = ast.Constant(value=True)
            return node

        def visit_ExceptHandler(self, node):
            if axis == "live-probe":
                node.body = [ast.Pass()]
            return node

    mutant_tree = ast.fix_missing_locations(DistributionDaemonCheckRemoval().visit(tree))
    namespace = dict(vars(daemon))
    exec(compile(mutant_tree, inspect.getfile(daemon.prove_distribution_mcp_daemon), "exec"), namespace)
    return namespace[daemon.prove_distribution_mcp_daemon.__name__]


def exercise_distribution_daemon_red_green():
    target = {"version": DAEMON_FIXTURE_VERSION, "sha": DAEMON_FIXTURE_SHA}
    consumer = {"pid": DAEMON_FIXTURE_PID, "pid_create_time": DAEMON_FIXTURE_CREATED,
                "supervision_ref": daemon.MCP_HTTP_LAUNCHD_LABEL}
    clean = {"pid": DAEMON_FIXTURE_PID, "imported_version": DAEMON_FIXTURE_VERSION,
             "metadata_version": DAEMON_FIXTURE_VERSION, "ledger_path": DAEMON_FIXTURE_LEDGER_PATH,
             "gate_enforcing": True,
             "served": {"sha": DAEMON_FIXTURE_SHA, "dirty": False}}
    state = {"status": copy.deepcopy(clean), "broken_probe": False, "leaked": False}
    policy = {"mcp_endpoint": DAEMON_FIXTURE_ENDPOINT}

    def answer_distribution_fixture_rpc(endpoint, method, params, timeout):
        assert endpoint == DAEMON_FIXTURE_ENDPOINT and timeout > 0
        if state["broken_probe"]:
            raise OSError("fixture live probe failure")
        if method == "initialize":
            return {"serverInfo": {"version": DAEMON_FIXTURE_VERSION}}
        assert method == "tools/call" and params["name"] == daemon.DISTRIBUTION_VERSION_TOOL
        return {"structuredContent": state["status"], "isError": False}

    def repair_distribution_fixture_daemon(**arguments):
        assert arguments == {"apply": True, "consumer_id": DAEMON_FIXTURE_PID, "all_supervised": True}
        state.update(status=copy.deepcopy(clean), broken_probe=False, leaked=False)
        return {daemon.fleet.FLEET_RESTART_REQUESTED_KEY: [{"pid": DAEMON_FIXTURE_PID}]}

    def verify_distribution_fixture_restart(**arguments):
        repair_distribution_fixture_daemon(apply=True, consumer_id=DAEMON_FIXTURE_PID, all_supervised=True)
        return {"verified": True, "loaded_sha": DAEMON_FIXTURE_SHA, "intended_sha": DAEMON_FIXTURE_SHA,
                "reason": "verified"}

    def inspect_distribution_fixture_fds(pid, ledger_path=None, soft_limit=None, connection_counts_reader=None):
        assert pid == DAEMON_FIXTURE_PID
        assert ledger_path == DAEMON_FIXTURE_LEDGER_PATH
        return {"fd_ok": not state["leaked"], "reason": "fixture leaked ledger fd"}

    mutations = (
        ("sha", lambda: state["status"]["served"].update(sha=DAEMON_FIXTURE_OLD_SHA)),
        ("version", lambda: state["status"].update(imported_version=DAEMON_FIXTURE_OLD_VERSION)),
        ("metadata", lambda: state["status"].update(metadata_version=DAEMON_FIXTURE_OLD_VERSION)),
        ("dirty", lambda: state["status"]["served"].update(dirty=True)),
        ("live-probe", lambda: state.update(broken_probe=True)),
        ("fd", lambda: state.update(leaked=True)),
        ("gate", lambda: state["status"].update(gate_enforcing=False)),
    )
    with patch.object(daemon.fleet, "running_consumers", return_value=[consumer]), \
         patch.object(daemon.fleet, "_classify_fleet_pid_identity", return_value=daemon.fleet._FLEET_PID_VERIFIED_LIVE), \
         patch.object(daemon, "request_distribution_mcp_rpc", side_effect=answer_distribution_fixture_rpc), \
         patch.object(daemon.fleet, "restart_stale", side_effect=repair_distribution_fixture_daemon) as restart, \
         patch.object(daemon, "restart_and_verify_live_mcp", side_effect=verify_distribution_fixture_restart), \
         patch.object(lifecycle, "attest_mcp_process_descriptors", side_effect=inspect_distribution_fixture_fds):
        for label, mutate in mutations:
            mutate()
            red = daemon.attest_distribution_daemons(target, check=True, settings=policy)
            assert len(red) == 1 and red[0]["straggler_reason"], label
            restart.assert_not_called()
            green = daemon.attest_distribution_daemons(target, settings=policy)
            assert len(green) == 1 and green[0]["straggler_reason"] is None, label
            restart.reset_mock()
        assert daemon.attest_distribution_daemons(target, check=True, settings=policy)[0]["straggler_reason"] is None
        with patch.object(daemon, "restart_and_verify_live_mcp", return_value={"verified": False,
                "loaded_sha": DAEMON_FIXTURE_OLD_SHA, "intended_sha": DAEMON_FIXTURE_SHA, "reason": "old"}):
            failed_restart = daemon.attest_distribution_daemons(target, settings=policy)[0]
            assert failed_restart["straggler_reason"] and not failed_restart["healthy"]
        # Removing each input check makes its corresponding red assertion fail.
        for label, mutate in mutations:
            mutate()
            mutant = build_distribution_daemon_check_mutant(label)
            with patch.object(daemon, "prove_distribution_mcp_daemon", side_effect=mutant):
                try:
                    rows = daemon.attest_distribution_daemons(target, check=True, settings=policy)
                    assert rows[0]["straggler_reason"], label
                except AssertionError:
                    pass
                else:
                    raise AssertionError(f"removed {label} check survived red assertion")
            repair_distribution_fixture_daemon(apply=True, consumer_id=DAEMON_FIXTURE_PID, all_supervised=True)
    print("[OK] daemon old SHA/version/metadata, failed live probe, leaked fd red→restart→green; load-bearing proof")


def exercise_distribution_descriptor_external_process():
    ledger = Path(DAEMON_FIXTURE_LEDGER_PATH).resolve()
    process = SimpleNamespace(open_files=lambda: [SimpleNamespace(path=str(ledger), fd=DAEMON_FIXTURE_FD)],
                              num_fds=lambda: DAEMON_FIXTURE_DESCRIPTOR_COUNT)
    with patch.object(lifecycle.psutil, "Process", return_value=process), \
         patch.object(lifecycle.config, "db_path", return_value=DAEMON_FIXTURE_LEDGER_PATH), \
         patch.object(lifecycle, "mcp_descriptor_policy", return_value=(
             DAEMON_FIXTURE_SOFT_LIMIT, DAEMON_FIXTURE_FRACTION, 1.0)):
        counts = {"live_managed_connections": 0, "transient_raw_ledger_connections": 0, "ledger_connection_high_water": 0}
        assert lifecycle.attest_mcp_process_descriptors(DAEMON_FIXTURE_PID, soft_limit=DAEMON_FIXTURE_SOFT_LIMIT, connection_counts_reader=lambda: counts)["fd_ok"]
        process.open_files = lambda: [SimpleNamespace(path=str(ledger), fd=DAEMON_FIXTURE_FD),
                                      SimpleNamespace(path=str(ledger), fd=DAEMON_FIXTURE_FD + 1)]
        assert not lifecycle.attest_mcp_process_descriptors(DAEMON_FIXTURE_PID, soft_limit=DAEMON_FIXTURE_SOFT_LIMIT, connection_counts_reader=lambda: counts)["fd_ok"]
        process.open_files = lambda: []
        assert lifecycle.attest_mcp_process_descriptors(DAEMON_FIXTURE_PID, soft_limit=DAEMON_FIXTURE_SOFT_LIMIT, connection_counts_reader=lambda: counts)["fd_ok"]
        assert lifecycle.attest_mcp_process_descriptors(DAEMON_FIXTURE_PID, soft_limit=DAEMON_FIXTURE_SOFT_LIMIT)["fd_ok"] is None
        process.open_files = lambda: [SimpleNamespace(path=str(ledger), fd=DAEMON_FIXTURE_FD)]
        assert lifecycle.attest_mcp_process_descriptors(DAEMON_FIXTURE_PID, soft_limit=DAEMON_FIXTURE_SOFT_LIMIT, connection_counts_reader=lambda: counts)["fd_ok"]
    print("[OK] external descriptor proof sees configured ledger leak and recovery")


def exercise_distribution_handoff_identity():
    old_pid = DAEMON_FIXTURE_PID
    new_pid = old_pid + 1
    consumer = {"pid": old_pid, "pid_create_time": DAEMON_FIXTURE_CREATED,
                "supervision_ref": daemon.MCP_HTTP_LAUNCHD_LABEL}
    service = {"label_used": daemon.MCP_HTTP_LAUNCHD_LABEL, "listener_pid": new_pid,
               "listener_create_time": DAEMON_FIXTURE_CREATED}
    with patch.object(daemon.fleet, "_classify_fleet_pid_identity",
                      side_effect=lambda pid, created, version: (daemon.fleet._FLEET_PID_GONE if pid == old_pid
                                                                 else daemon.fleet._FLEET_PID_VERIFIED_LIVE)), \
         patch.object(daemon, "inspect_live_mcp_service", return_value=service):
        assert daemon.verify_distribution_mcp_handoff(consumer, new_pid, DAEMON_FIXTURE_ENDPOINT, {})
        service["listener_pid"] = old_pid
        assert not daemon.verify_distribution_mcp_handoff(consumer, new_pid, DAEMON_FIXTURE_ENDPOINT, {})
        service["listener_pid"] = new_pid
        service["label_used"] = "unrelated"
        assert not daemon.verify_distribution_mcp_handoff(consumer, new_pid, DAEMON_FIXTURE_ENDPOINT, {})
    status = {"pid": new_pid, "imported_version": DAEMON_FIXTURE_VERSION,
              "metadata_version": DAEMON_FIXTURE_VERSION, "ledger_path": DAEMON_FIXTURE_LEDGER_PATH,
              "gate_enforcing": True, "descriptor_soft_limit": DAEMON_FIXTURE_SOFT_LIMIT,
              "served": {"sha": DAEMON_FIXTURE_SHA, "dirty": False}}
    target = {"version": DAEMON_FIXTURE_VERSION, "sha": DAEMON_FIXTURE_SHA}
    consumer["endpoint"] = DAEMON_FIXTURE_ENDPOINT
    service.update(label_used=daemon.MCP_HTTP_LAUNCHD_LABEL, listener_pid=new_pid)
    def answer_handoff_fixture_rpc(endpoint, method, params, timeout):
        if method == "initialize":
            return {"serverInfo": {"version": DAEMON_FIXTURE_VERSION}}
        return {"structuredContent": status}
    def classify_handoff_fixture_pid(pid, created, version):
        return daemon.fleet._FLEET_PID_GONE if pid == old_pid else daemon.fleet._FLEET_PID_VERIFIED_LIVE
    with patch.object(daemon, "request_distribution_mcp_rpc", side_effect=answer_handoff_fixture_rpc), \
         patch.object(daemon.fleet, "_classify_fleet_pid_identity", side_effect=classify_handoff_fixture_pid), \
         patch.object(daemon, "inspect_live_mcp_service", return_value=service), \
         patch.object(daemon.psutil, "Process", return_value=SimpleNamespace(create_time=lambda: DAEMON_FIXTURE_CREATED)), \
         patch.object(lifecycle, "attest_mcp_process_descriptors", return_value={"fd_ok": True}):
        assert daemon.prove_distribution_mcp_daemon(consumer, target, {"probe_timeout_s": 1})["healthy"]
        service["listener_pid"] = old_pid
        assert not daemon.prove_distribution_mcp_daemon(consumer, target, {"probe_timeout_s": 1})["healthy"]
        service["listener_pid"] = new_pid
        status["served"]["sha"] = DAEMON_FIXTURE_OLD_SHA
        assert not daemon.prove_distribution_mcp_daemon(consumer, target, {"probe_timeout_s": 1})["on_version"]
    print("[OK] replacement bound to launchd owner and listener; unrelated responders rejected")


def exercise_distribution_daemon_enumeration():
    target = {"version": DAEMON_FIXTURE_VERSION, "sha": DAEMON_FIXTURE_SHA}
    consumers = [{"pid": DAEMON_FIXTURE_PID, "supervision_ref": daemon.MCP_STDIO_LAUNCHD_LABEL}]
    with patch.object(daemon.fleet, "running_consumers", return_value=consumers), \
         patch.object(daemon.fleet, "_classify_fleet_pid_identity", return_value=daemon.fleet._FLEET_PID_UNVERIFIABLE), \
         patch.object(lifecycle, "attest_mcp_process_descriptors", return_value={"fd_ok": False}), \
         patch.object(daemon, "request_distribution_mcp_rpc", side_effect=OSError("offline")):
        rows = daemon.attest_distribution_daemons(target, check=True,
                                                  settings={"mcp_endpoint": DAEMON_FIXTURE_ENDPOINT})
        assert len(rows) == 2
        stdio = next(row for row in rows if row["surface"] == f"mcp-process:{DAEMON_FIXTURE_PID}")
        assert stdio["kind"] == "attestation" and stdio["straggler_reason"]
        assert stdio["healthy"] is None and stdio["on_version"] is None
        assert next(row for row in rows if row is not stdio)["straggler_reason"]
        assert {row["surface"] for row in rows} == {f"mcp-process:{DAEMON_FIXTURE_PID}", DAEMON_FIXTURE_ENDPOINT}
        with patch.object(daemon.fleet, "restart_stale") as restart, \
             patch.object(daemon, "restart_and_verify_live_mcp", return_value={"verified": True}):
            applied = daemon.attest_distribution_daemons(target, settings={"mcp_endpoint": DAEMON_FIXTURE_ENDPOINT})
        restart.assert_not_called()
        assert next(row for row in applied if row["surface"] == stdio["surface"])["kind"] == stdio["kind"]
        unknown = {"pid": DAEMON_FIXTURE_PID, "cmdline": "spendguard mcp"}
        with patch.object(daemon.fleet, "running_consumers", return_value=[unknown]):
            unknown_rows = daemon.attest_distribution_daemons(target, check=True,
                settings={"mcp_endpoint": DAEMON_FIXTURE_ENDPOINT})
        assert next(row for row in unknown_rows if row["surface"] == stdio["surface"])["straggler_reason"]
    print("[OK] stdio is declared non-probeable; missing HTTP remains a straggler")


def exercise_distribution_wire_rpc():
    reply = {"jsonrpc": "2.0", "id": daemon.DISTRIBUTION_RPC_ID, "result": {"live": True}}
    class DistributionWireFixture:
        headers = {mcp_server.MCP_READ_ONLY_ATTESTATION_HEADER:
                   mcp_server.MCP_READ_ONLY_ATTESTATION_HEADER_VALUE}
        def __enter__(self):
            return self

        def __exit__(self, *exception):
            return False

        def read(self):
            return json.dumps(reply).encode()

    with patch.object(daemon, "urlopen", return_value=DistributionWireFixture()) as request:
        assert daemon.request_distribution_mcp_rpc(DAEMON_FIXTURE_ENDPOINT, "initialize", {}, 1.0) == {"live": True}
        assert json.loads(request.call_args.args[0].data)["method"] == "initialize"
        assert json.loads(request.call_args.args[0].data)["params"]["_meta"][
            mcp_server.MCP_READ_ONLY_ATTESTATION_META_KEY] is True
        assert request.call_args_list[0].args[0].method == "HEAD"
        DistributionWireFixture.headers = {}
        request.reset_mock()
        try:
            daemon.request_distribution_mcp_rpc(DAEMON_FIXTURE_ENDPOINT, "initialize", {}, 1.0)
        except ValueError:
            pass
        else:
            raise AssertionError("legacy HTTP daemon accepted without read-only capability")
        assert request.call_count == 1 and request.call_args.args[0].method == "HEAD"
    print("[OK] live proof uses HTTP JSON-RPC request seam, without network in tests")


def exercise_distribution_probe_prevents_http_self_restart():
    """A stale daemon must remain observable throughout a read-only check."""
    from spendguard import release
    with patch.object(mcp_server, "_arm_and_verify_mcp_daemon_gate"):
        handler_class = mcp_server.build_mcp_http_handler()
    handler = object.__new__(handler_class)
    handler.path = daemon.DISTRIBUTION_MCP_PATH
    handler.wfile = io.BytesIO()
    handler.connection = SimpleNamespace()
    with patch.object(handler_class, "send_response") as head_status, \
         patch.object(handler_class, "send_header") as head_header, \
         patch.object(handler_class, "end_headers"), \
         patch.object(mcp_server, "handle") as head_dispatch, \
         patch.object(release, "should_respawn") as head_respawn:
        handler.do_HEAD()
        head_status.assert_called_once_with(mcp_server.HTTPStatus.OK)
        head_header.assert_any_call(mcp_server.MCP_READ_ONLY_ATTESTATION_HEADER,
                                    mcp_server.MCP_READ_ONLY_ATTESTATION_HEADER_VALUE)
        head_dispatch.assert_not_called()
        head_respawn.assert_not_called()
    with patch.object(handler_class, "_send"), \
         patch.object(mcp_server, "_mcp_http_request_ledger_lifetime"), \
         patch.object(mcp_server, "handle", return_value={}), \
         patch.object(mcp_server, "_auto_respawn_enabled", return_value=True), \
         patch.object(release, "should_respawn", return_value=True), \
         patch("os._exit") as exit_process:
        for method, params in (("initialize", {}), ("tools/call", {"name": daemon.DISTRIBUTION_VERSION_TOOL})):
            params["_meta"] = {mcp_server.MCP_READ_ONLY_ATTESTATION_META_KEY: True}
            payload = json.dumps({"jsonrpc": "2.0", "id": daemon.DISTRIBUTION_RPC_ID,
                                  "method": method, "params": params}).encode()
            handler.headers = {mcp_server.HTTP_CONTENT_LENGTH_HEADER: str(len(payload))}
            handler.rfile = io.BytesIO(payload)
            handler.do_POST()
        exit_process.assert_not_called()
        payload = json.dumps({"jsonrpc": "2.0", "id": daemon.DISTRIBUTION_RPC_ID,
                              "method": "initialize", "params": {}}).encode()
        handler.headers = {mcp_server.HTTP_CONTENT_LENGTH_HEADER: str(len(payload))}
        handler.rfile = io.BytesIO(payload)
        handler.do_POST()
        exit_process.assert_called_once_with(0)
    print("[OK] attestation initialize/version requests cannot restart stale HTTP daemon; ordinary self-heal preserved")


def exercise_distribution_missing_http_owner_restart():
    target = {"version": DAEMON_FIXTURE_VERSION, "sha": DAEMON_FIXTURE_SHA}
    consumer = {"pid": DAEMON_FIXTURE_PID, "pid_create_time": DAEMON_FIXTURE_CREATED,
                "supervision_ref": daemon.MCP_HTTP_LAUNCHD_LABEL}
    proof = {"surface": DAEMON_FIXTURE_ENDPOINT, "kind": "daemon", "on_version": True,
             "healthy": True, "fd_ok": True, "straggler_reason": None, "evidence": {}}
    with patch.object(daemon.fleet, "running_consumers", return_value=[]), \
         patch.object(daemon.fleet, "fleet_control_restarts_enabled", return_value=True), \
         patch.object(daemon, "restart_and_verify_live_mcp", return_value={"verified": True}) as verify, \
         patch.object(daemon, "prove_distribution_mcp_daemon", return_value=proof) as attest:
        rows = daemon.attest_distribution_daemons(target, settings={"mcp_endpoint": DAEMON_FIXTURE_ENDPOINT})
        verify.assert_called_once()
        assert attest.call_args.args[0].get("pid") is None
        assert rows[0]["action_taken"] == "restart-verified" and not rows[0]["straggler_reason"]
    print("[OK] missing HTTP owner requests shared launchd restart without blocking")


def exercise_live_mcp_restart_verification():
    service = {"label_used": "fixture.service", "package_owned": False, "reason": "not package-owned"}
    state = {"sha": DAEMON_FIXTURE_OLD_SHA}
    with patch.object(daemon, "inspect_live_mcp_service", return_value=service), \
         patch.object(daemon.fleet, "fleet_control_restarts_enabled", return_value=True), \
         patch.object(daemon.fleet, "kickstart_declared_launchd_consumer", return_value={"ok": True}), \
         patch.object(daemon, "read_live_mcp_release_status",
                      side_effect=lambda settings: {"served": {"sha": state["sha"]}}):
        red = daemon.restart_and_verify_live_mcp(intended_sha=DAEMON_FIXTURE_SHA, timeout_s=0)
        assert not red["verified"] and red["loaded_sha"] == DAEMON_FIXTURE_OLD_SHA
        assert red["package_owned"] is False and red["label_used"] == service["label_used"]
        state["sha"] = DAEMON_FIXTURE_SHA
        green = daemon.restart_and_verify_live_mcp(intended_sha=DAEMON_FIXTURE_SHA, timeout_s=0)
        assert green["verified"] and green["loaded_sha"] == DAEMON_FIXTURE_SHA
    print("[OK] unchanged live SHA fails verification; correct reload passes and ownership is recorded")


def exercise_live_mcp_delayed_listener_verification():
    absent = {"label_used": None, "package_owned": None, "listener_present": False,
              "reason": "no MCP HTTP listener present"}
    present = {"label_used": daemon.MCP_HTTP_LAUNCHD_LABEL, "package_owned": True,
               "listener_present": True, "reason": "package-owned MCP service"}
    inspections = [absent] * DAEMON_FIXTURE_LISTENER_DELAY_POLLS + [present]
    clock = {"now": DAEMON_FIXTURE_CLOCK_START_S}

    def advance_fixture_clock(seconds):
        clock["now"] += seconds

    with patch.object(daemon, "inspect_live_mcp_service", side_effect=inspections), \
         patch.object(daemon.fleet, "fleet_control_restarts_enabled", return_value=True), \
         patch.object(daemon.fleet, "kickstart_declared_launchd_consumer", return_value={"ok": True}) as kickstart, \
         patch.object(daemon, "read_live_mcp_release_status",
                      return_value={"served": {"sha": DAEMON_FIXTURE_SHA}}), \
         patch.object(daemon, "time", private_module_time(
             daemon, monotonic=lambda: clock["now"], sleep=advance_fixture_clock)):
        result = daemon.restart_and_verify_live_mcp(
            intended_sha=DAEMON_FIXTURE_SHA,
            timeout_s=daemon.MCP_RESTART_POLL_INTERVAL_S * (DAEMON_FIXTURE_LISTENER_DELAY_POLLS + 1))
    assert result["verified"] is True and result["package_owned"] is True
    assert result["loaded_sha"] == DAEMON_FIXTURE_SHA
    kickstart.assert_called_once_with(daemon.MCP_HTTP_LAUNCHD_LABEL)

    clock["now"] = DAEMON_FIXTURE_CLOCK_START_S
    with patch.object(daemon, "inspect_live_mcp_service", return_value=absent), \
         patch.object(daemon.fleet, "fleet_control_restarts_enabled", return_value=True), \
         patch.object(daemon.fleet, "kickstart_declared_launchd_consumer") as absent_kickstart, \
         patch.object(daemon, "read_live_mcp_release_status") as absent_status, \
         patch.object(daemon, "time", private_module_time(
             daemon, monotonic=lambda: clock["now"], sleep=advance_fixture_clock)):
        result = daemon.restart_and_verify_live_mcp(
            intended_sha=DAEMON_FIXTURE_SHA,
            timeout_s=daemon.MCP_RESTART_POLL_INTERVAL_S * DAEMON_FIXTURE_ABSENT_WINDOW_POLLS)
    assert result["verified"] is False and result["reason"] == absent["reason"]
    assert result["package_owned"] is None and result["label_used"] is None
    absent_kickstart.assert_not_called()
    absent_status.assert_not_called()
    print("[OK] delayed listener is polled to verification; absent listener fails closed at deadline")


def exercise_live_mcp_unowned_service_finding():
    port = 43123
    label = "fixture.unowned.service"
    responses = [SimpleNamespace(stdout=f"{DAEMON_FIXTURE_PID}\n", returncode=0, stderr=""),
                 SimpleNamespace(stdout=f"{DAEMON_FIXTURE_PID}\t0\t{label}\n", returncode=0, stderr="")]
    with patch.object(daemon.subprocess, "run", side_effect=responses), \
         patch.object(daemon.psutil, "Process", return_value=SimpleNamespace(create_time=lambda: DAEMON_FIXTURE_CREATED)), \
         patch.object(daemon.fleet, "running_consumers", return_value=[]):
        finding = daemon.inspect_live_mcp_service({"mcp_endpoint": f"http://fixture.invalid:{port}/mcp"})
    assert finding["label_used"] == label and finding["package_owned"] is False
    assert "not package-owned" in finding["reason"]
    print("[OK] listener owned by an external launchd label produces an ownership finding")


def exercise_live_mcp_absent_listener_finding():
    response = SimpleNamespace(stdout="", returncode=1, stderr="")
    with patch.object(daemon.subprocess, "run", return_value=response):
        finding = daemon.inspect_live_mcp_service()
    assert finding["listener_present"] is False and finding["package_owned"] is None
    print("[OK] no listener is distinguished from an unknown owner")


def exercise_distribution_daemon_inventory_unreviewed():
    with patch.object(daemon.fleet, "running_consumers", return_value=[
        {"classification": "UNREVIEWED", "error": "consumer registry enumeration failed"}
    ]):
        rows = daemon.attest_distribution_daemons({"sha": "fixture"}, check=True, settings={})
    assert rows[0]["surface"] == "consumer registry" and not rows[0]["healthy"]
    assert "enumeration failed" in rows[0]["straggler_reason"]
    print("[OK] daemon inventory failure is a named unreviewed row")


def exercise_live_mcp_inventory_gap_refuses_ownership():
    label = daemon.MCP_HTTP_LAUNCHD_LABEL
    responses = [SimpleNamespace(stdout=f"{DAEMON_FIXTURE_PID}\n", returncode=0, stderr=""),
                 SimpleNamespace(stdout=f"{DAEMON_FIXTURE_PID}\t0\t{label}\n", returncode=0, stderr="")]
    gap = {"classification": "UNREVIEWED", "inventory_surface": "fixture inventory", "error": "fixture failure"}
    with patch.object(daemon.subprocess, "run", side_effect=responses), \
         patch.object(daemon.fleet, "running_consumers", return_value=[gap]):
        finding = daemon.inspect_live_mcp_service({"mcp_endpoint": "http://fixture.invalid:443/mcp"})
    assert finding["package_owned"] is None
    assert gap["inventory_surface"] in finding["reason"] and gap["error"] in finding["reason"]
    print("[OK] MCP ownership refuses an unreviewed consumer inventory")


def exercise_fleet_cli_inventory_gap_exit():
    from spendguard.interface import cli
    gap = {"pid": 0, "classification": "UNREVIEWED", "inventory_surface": "fixture inventory", "error": "fixture failure"}
    summary = {"green": None, "n": 0, "stale": 0, "stale_rows_awaiting_prune": 0,
               "unreviewed": 1, "consumers": [gap]}
    with patch.object(daemon.fleet, "running_consumers", return_value=[gap]), \
         patch.object(daemon.fleet, "fleet_summary", return_value=summary), \
         patch.object(daemon.fleet, "restart_stale", return_value={daemon.fleet.FLEET_RESTART_FAILURE_KEY: [gap]}), \
         patch("sys.stdout", new_callable=io.StringIO) as output:
        assert cli.cli_core_fleet(["consumers"], "fleet", []) == 1
        assert cli.cli_core_fleet(["consumers", "--json"], "fleet", []) == 1
        assert cli.cli_core_fleet([], "fleet", []) == 1
        assert gap["inventory_surface"] in output.getvalue() and "pid 0" not in output.getvalue()
        assert cli.cli_core_fleet(["--json"], "fleet", []) == 1
        assert cli.cli_core_fleet(["--restart"], "fleet", []) == 1
    print("[OK] fleet CLI reports inventory gap and exits nonzero")


if __name__ == "__main__":
    exercise_fleet_cli_inventory_gap_exit()
    exercise_live_mcp_inventory_gap_refuses_ownership()
    exercise_distribution_daemon_inventory_unreviewed()
    exercise_distribution_daemon_red_green()
    exercise_distribution_descriptor_external_process()
    exercise_distribution_handoff_identity()
    exercise_distribution_daemon_enumeration()
    exercise_distribution_wire_rpc()
    exercise_distribution_probe_prevents_http_self_restart()
    exercise_distribution_missing_http_owner_restart()
    exercise_live_mcp_restart_verification()
    exercise_live_mcp_delayed_listener_verification()
    exercise_live_mcp_unowned_service_finding()
    exercise_live_mcp_absent_listener_finding()
