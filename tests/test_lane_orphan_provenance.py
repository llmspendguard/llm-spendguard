"""Lane orphan decisions require recorded ownership or declared workdir provenance."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-orphan-provenance-")
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import psutil

from spendguard.manage.token_operations import lane_orphan_provenance
from spendguard.manage.token_operations.lane_orphan_provenance import classify_lane_orphan_provenance
from spendguard.manage.token_operations.process_group_reaper import LANE_OWNER_MARKER_ENV, run_owned_lane_subprocess

TEST_ROOT = 73001
TEST_INIT = 1


def test_lane_marker_from_dead_owner_identifies_leak():
    marker = json.dumps({"pid": TEST_ROOT, "create_time": 1, "psutil_version": psutil.__version__})
    rows = {TEST_ROOT: {"ppid": TEST_INIT, "sid": TEST_ROOT, "pgid": TEST_ROOT}}
    original = lane_orphan_provenance.classify_recorded_owner_liveness
    try:
        lane_orphan_provenance.classify_recorded_owner_liveness = lambda *_: "dead"
        assert classify_lane_orphan_provenance(TEST_ROOT, rows, {TEST_ROOT}, lambda _: (marker, None))[0] == "LEAKED"
    finally:
        lane_orphan_provenance.classify_recorded_owner_liveness = original
    assert classify_lane_orphan_provenance(TEST_ROOT, rows, {TEST_ROOT}, lambda _: (None, None)) is None


def test_unattributable_lane_inspection_is_undetermined():
    rows = {TEST_ROOT: {"ppid": TEST_INIT, "sid": TEST_ROOT, "pgid": TEST_ROOT}}
    with patch.object(lane_orphan_provenance, "read_recorded_lane_group", return_value=None):
        assert classify_lane_orphan_provenance(TEST_ROOT, rows, {TEST_ROOT}, lambda _: ("invalid JSON", None)) is None
        assert classify_lane_orphan_provenance(TEST_ROOT, rows, {TEST_ROOT}, lambda _: (None, None)) is None
        assert classify_lane_orphan_provenance(TEST_ROOT, rows, {TEST_ROOT},
            lambda _: (_ for _ in ()).throw(psutil.AccessDenied(TEST_ROOT)))[0] == "UNDETERMINED"


def test_gone_lane_group_record_is_removed():
    from spendguard import config
    with tempfile.TemporaryDirectory() as temporary, patch.object(config, "HOME", Path(temporary)):
        directory = Path(temporary) / lane_orphan_provenance.LANE_PROVENANCE_DIRECTORY
        directory.mkdir()
        record = directory / f"{TEST_ROOT}.json"
        record.write_text(json.dumps({"pgid": TEST_ROOT, "root_pid": TEST_ROOT}))
        lane_orphan_provenance.sweep_stale_lane_group_records({})
        assert not record.exists()


def test_terminal_archives_are_not_opened_for_lane_ownership():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "finished.tar.gz").write_bytes(b"archived terminal execution")
        store = {"root": root, "state_filename": "state.json", "terminal_states": ["done"]}
        with patch("tarfile.open", side_effect=AssertionError("terminal archive was opened")):
            assert lane_orphan_provenance.read_lane_group_journal_store_ownership({}, store) == \
                lane_orphan_provenance.LANE_JOURNAL_NOT_OWNED


def test_lane_runner_sets_owner_marker():
    result = run_owned_lane_subprocess([sys.executable, "-c",
                                        "import os,sys; print(os.environ[sys.argv[1]])", LANE_OWNER_MARKER_ENV],
                                       capture_output=True, text=True, check=True)
    marker = json.loads(result.stdout)
    assert marker["pid"] == os.getpid()
    assert marker["create_time"] == psutil.Process(os.getpid()).create_time()


def test_unattributed_inventory_is_counted():
    from spendguard.manage.token_operations.mcp_orphan_inventory import scan_configured_mcp_orphans
    rows = {TEST_ROOT: {"pid": TEST_ROOT, "ppid": TEST_INIT, "sid": TEST_ROOT,
                        "pgid": TEST_ROOT, "rss": 1, "argv": ["unattributed"], "argv_error": None}}
    sections = []
    with patch.object(lane_orphan_provenance, "read_recorded_lane_group", return_value=None):
        result = scan_configured_mcp_orphans(snapshot_reader=lambda: rows, protected_reader=set,
            command_reader=dict, peer_probe=lambda *_: (None, "unknown"), sections=sections,
            lane_classifier=lambda pid, snapshot, members: classify_lane_orphan_provenance(
                pid, snapshot, members, lambda _: (None, None)))
    assert result == []
    assert next(section for section in sections if section["name"] == "lane_orphans")["unattributed_ppid1_count"] == 1


def test_lane_spawn_boundaries_record_and_export_provenance():
    import inspect
    from spendguard.generate.execution import codex_exec
    from spendguard.manage.token_operations import delegate_router, process_group_reaper, warm_stdio_daemon
    boundaries = (process_group_reaper.run_owned_lane_subprocess, codex_exec._run_cold_codex_with_reaper,
                  delegate_router._launch_detached_delegate_worker, warm_stdio_daemon._WarmStdioJsonRpcDaemon._spawn)
    for boundary in boundaries:
        assert "spawn_recorded_lane_process(" in inspect.getsource(boundary), boundary
    shared = inspect.getsource(process_group_reaper.spawn_recorded_lane_process)
    assert "record_owned_lane_group(" in shared and "LANE_OWNER_MARKER_ENV" in shared


def test_lane_owner_is_recorded_before_memory_watcher_starts():
    from types import SimpleNamespace
    from spendguard.manage.token_operations import dispatch
    from spendguard.manage.token_operations import process_group_reaper

    events = []
    guard = SimpleNamespace(reserve_machine_memory=lambda *_, **__: True,
                            free_machine_memory=lambda: events.append("free"),
                            take_machine_memory_reservation=lambda child: None,
                            track_machine_memory_watcher=lambda watcher: None)

    class StandinWatcher:
        def __init__(self, **kwargs):
            pass

        def start(self):
            events.append("watcher")

    child = SimpleNamespace(pid=TEST_ROOT)
    with patch.object(dispatch, "machine_guard_for_lane_program", return_value=guard), \
            patch.object(process_group_reaper.subprocess, "Popen", return_value=child), \
            patch.object(process_group_reaper.threading, "Thread", StandinWatcher), \
            patch.object(process_group_reaper, "record_owned_lane_group",
                         side_effect=lambda *args, **kwargs: events.append("owner")):
        assert process_group_reaper.spawn_recorded_lane_process([sys.executable], lane="standin") is child
    assert events == ["owner", "watcher"]


def test_lane_unreadable_environment_is_named_unknown():
    from types import SimpleNamespace
    rows = {TEST_ROOT: {"ppid": TEST_INIT, "sid": TEST_ROOT, "pgid": TEST_ROOT}}
    chained = SystemError("psutil extension failed")
    chained.__cause__ = PermissionError("environment denied")
    for error in (psutil.AccessDenied(TEST_ROOT), psutil.NoSuchProcess(TEST_ROOT),
                  PermissionError("environment denied"), chained):
        process = SimpleNamespace(environ=lambda error=error: (_ for _ in ()).throw(error), cwd=lambda: None)
        with patch.object(lane_orphan_provenance, "read_recorded_lane_group", return_value=None), \
             patch.object(lane_orphan_provenance.psutil, "Process", return_value=process):
            verdict = classify_lane_orphan_provenance(TEST_ROOT, rows, {TEST_ROOT})
        if isinstance(error, psutil.NoSuchProcess):
            assert verdict is None
        else:
            assert verdict[0] == "UNDETERMINED" and "environment" in verdict[3]


def test_lane_context_only_procargs_error_is_undetermined():
    from types import SimpleNamespace

    def raise_lane_context_only_procargs_error():
        try:
            raise PermissionError("environment denied")
        except PermissionError:
            raise SystemError("procargs read failed")

    rows = {TEST_ROOT: {"ppid": TEST_INIT, "sid": TEST_ROOT, "pgid": TEST_ROOT}}
    process = SimpleNamespace(environ=raise_lane_context_only_procargs_error, cwd=lambda: None)
    with patch.object(lane_orphan_provenance, "read_recorded_lane_group", return_value=None), \
         patch.object(lane_orphan_provenance.psutil, "Process", return_value=process):
        verdict = classify_lane_orphan_provenance(TEST_ROOT, rows, {TEST_ROOT})
    assert verdict[0] == "UNDETERMINED"
    assert "environment unreadable" in verdict[3]


def test_lane_context_only_gone_process_is_ignored():
    from types import SimpleNamespace

    def raise_lane_context_only_gone_error():
        try:
            raise psutil.NoSuchProcess(TEST_ROOT)
        except psutil.NoSuchProcess:
            raise SystemError("procargs read failed")

    rows = {TEST_ROOT: {"ppid": TEST_INIT, "sid": TEST_ROOT, "pgid": TEST_ROOT}}
    process = SimpleNamespace(environ=raise_lane_context_only_gone_error, cwd=lambda: None)
    with patch.object(lane_orphan_provenance, "read_recorded_lane_group", return_value=None), \
         patch.object(lane_orphan_provenance.psutil, "Process", return_value=process):
        assert classify_lane_orphan_provenance(TEST_ROOT, rows, {TEST_ROOT}) is None


if __name__ == "__main__":
    test_lane_unreadable_environment_is_named_unknown()
    test_terminal_archives_are_not_opened_for_lane_ownership()
    test_lane_spawn_boundaries_record_and_export_provenance()
    test_lane_owner_is_recorded_before_memory_watcher_starts()
    test_unattributed_inventory_is_counted()
    test_lane_marker_from_dead_owner_identifies_leak()
    test_lane_runner_sets_owner_marker()
    test_unattributable_lane_inspection_is_undetermined()
    test_gone_lane_group_record_is_removed()
    test_lane_context_only_procargs_error_is_undetermined()
    test_lane_context_only_gone_process_is_ignored()
    print("lane provenance tests passed")
