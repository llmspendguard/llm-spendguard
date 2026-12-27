"""Owner-side process snapshots must keep live and unverifiable MCP trees."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-mcp-orphan-owner-snapshot-")
from unittest.mock import patch

from spendguard.manage.token_operations.mcp_orphan_inventory import (
    classify_mcp_owner_tree, read_mcp_process_snapshot, scan_configured_mcp_orphans,
)

TEST_OWNER = 51
TEST_ROOT = 52
TEST_CHILD = 53
TEST_INIT = 1


def _owner_snapshot_row(pid, ppid, pgid, sid):
    return {"pid": pid, "ppid": ppid, "pgid": pgid, "sid": sid, "rss": 1, "argv": []}


def test_mcp_live_owner_is_never_a_leak():
    rows = {TEST_OWNER: _owner_snapshot_row(TEST_OWNER, TEST_INIT, TEST_OWNER, TEST_OWNER),
            TEST_ROOT: _owner_snapshot_row(TEST_ROOT, TEST_OWNER, TEST_ROOT, TEST_ROOT),
            TEST_CHILD: _owner_snapshot_row(TEST_CHILD, TEST_ROOT, TEST_ROOT, TEST_ROOT)}
    assert classify_mcp_owner_tree(TEST_ROOT, rows)[0] == "LIVE"


def test_mcp_reparented_tree_requires_decisive_peer_proof():
    rows = {TEST_ROOT: _owner_snapshot_row(TEST_ROOT, TEST_INIT, TEST_ROOT, TEST_ROOT),
            TEST_CHILD: _owner_snapshot_row(TEST_CHILD, TEST_ROOT, TEST_ROOT, TEST_ROOT)}
    assert classify_mcp_owner_tree(TEST_ROOT, rows)[0] == "UNDETERMINED"
    assert classify_mcp_owner_tree(TEST_ROOT, rows, lambda *_: (False, "peer gone"))[0] == "LEAKED"
    assert classify_mcp_owner_tree(TEST_ROOT, rows, lambda *_: (True, "peer held"))[0] == "LIVE"


def test_mcp_live_session_prevents_reaping_even_if_peer_is_gone():
    rows = {TEST_OWNER: _owner_snapshot_row(TEST_OWNER, TEST_INIT, TEST_OWNER, TEST_OWNER),
            TEST_ROOT: _owner_snapshot_row(TEST_ROOT, TEST_INIT, TEST_ROOT, TEST_OWNER)}
    assert classify_mcp_owner_tree(TEST_ROOT, rows, lambda *_: (False, "peer gone"))[0] == "UNDETERMINED"


def test_mcp_inventory_never_signals_live_and_reaps_proven_leak():
    rows = {}
    for offset in range(5):
        pid = TEST_ROOT + offset
        rows[pid] = _owner_snapshot_row(pid, TEST_INIT, pid, pid)
        rows[pid]["argv"] = ["npm", "exec", "sample-mcp@latest"]
    commands = lambda: {"sample": ["npx", "-y", "sample-mcp@latest"]}
    peer = lambda pid, _members: (pid != TEST_ROOT, "fixture peer")
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.reap_process_group_bounded", return_value=True) as signal:
        result = scan_configured_mcp_orphans(execute=True, snapshot_reader=lambda: rows,
            protected_reader=set, peer_probe=peer, command_reader=commands, lane_classifier=lambda *_: None)
    assert [item["verdict"] for item in result].count("LIVE") == 4
    assert [item["root_pid"] for item in result if item["killed"]] == [TEST_ROOT]
    assert signal.call_count == 1


def test_mcp_snapshot_preserves_kernel_argv_and_reports_unreadable():
    from types import SimpleNamespace
    import psutil

    expected = ["interpreter", "-c", "import sys; sys.stdin.read()", "a'quote"]
    process = SimpleNamespace(cmdline=lambda: expected)
    output = SimpleNamespace(stdout=f"{TEST_ROOT} {TEST_OWNER} {TEST_ROOT} 1\n{TEST_CHILD} {TEST_OWNER} {TEST_CHILD} 1\n")
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run", return_value=output), \
         patch("spendguard.manage.token_operations.mcp_orphan_inventory.psutil.Process",
               side_effect=[process, psutil.AccessDenied(TEST_CHILD)]):
        rows = read_mcp_process_snapshot()
    assert rows[TEST_ROOT]["argv"] == expected
    assert "AccessDenied" in rows[TEST_CHILD]["argv_error"]
    result = scan_configured_mcp_orphans(snapshot_reader=lambda: rows, protected_reader=set,
        command_reader=lambda: {"fixture": expected}, peer_probe=lambda *_: (True, "peer"),
        lane_classifier=lambda *_: None)
    assert all(item["root_pid"] != TEST_CHILD for item in result)


def test_lane_recheck_ignores_rss_changes_but_rejects_identity_changes():
    original = _owner_snapshot_row(TEST_ROOT, TEST_INIT, TEST_ROOT, TEST_ROOT)
    for changed_field, should_signal in (("rss", True), ("pgid", False), ("argv", False)):
        changed = dict(original)
        changed[changed_field] = {"rss": original["rss"] + 1, "pgid": TEST_CHILD,
                                  "argv": ["different"]}[changed_field]
        snapshots = iter(({TEST_ROOT: original}, {TEST_ROOT: original}, {TEST_ROOT: changed}))
        with patch("spendguard.manage.token_operations.mcp_orphan_inventory.reap_process_group_bounded",
                   return_value=True) as signal:
            result = scan_configured_mcp_orphans(execute=True, snapshot_reader=lambda snapshots=snapshots: next(snapshots),
                protected_reader=set, command_reader=dict,
                lane_classifier=lambda *_: ("LEAKED", False, False, "owner gone"))
        assert result[0]["killed"] is should_signal, (changed_field, result)
        assert signal.called is should_signal


def test_lane_recheck_missing_process_tool_never_signals():
    row = _owner_snapshot_row(TEST_ROOT, TEST_INIT, TEST_ROOT, TEST_ROOT)
    snapshots = iter(({TEST_ROOT: row}, {TEST_ROOT: row}))
    def snapshot_then_missing():
        try:
            return next(snapshots)
        except StopIteration:
            raise FileNotFoundError("process tool missing") from None
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.reap_process_group_bounded") as signal:
        result = scan_configured_mcp_orphans(execute=True, snapshot_reader=snapshot_then_missing,
            protected_reader=set, command_reader=dict,
            lane_classifier=lambda *_: ("LEAKED", False, False, "owner gone"))
    assert result[0]["verdict"] == "UNDETERMINED"
    assert "process tool missing" in result[0]["evidence"] and not signal.called


def test_mcp_snapshot_gone_and_unknown_processes_are_safe():
    from types import SimpleNamespace
    import psutil

    output = SimpleNamespace(stdout=f"{TEST_ROOT} {TEST_INIT} {TEST_ROOT} 1\n")
    chained = SystemError("psutil extension failed")
    chained.__cause__ = PermissionError("argv denied")
    for error in (psutil.NoSuchProcess(TEST_ROOT), psutil.AccessDenied(TEST_ROOT),
                  PermissionError("argv denied"), chained):
        with patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run", return_value=output), \
             patch("spendguard.manage.token_operations.mcp_orphan_inventory.psutil.Process", side_effect=error):
            rows = read_mcp_process_snapshot()
        if isinstance(error, psutil.NoSuchProcess):
            assert TEST_ROOT not in rows
            continue
        assert rows[TEST_ROOT]["argv_error"]
        sections = []
        with patch("spendguard.manage.token_operations.mcp_orphan_inventory.reap_process_group_bounded") as signal:
            candidates = scan_configured_mcp_orphans(execute=True, snapshot_reader=lambda rows=rows: rows,
                protected_reader=set, command_reader=dict, sections=sections,
                lane_classifier=lambda *_: ("LEAKED", False, False, "owner gone"))
        assert any(item["root_pid"] == TEST_ROOT and item["verdict"] == "UNDETERMINED"
                   and "argv unreadable" in item["evidence"] for item in candidates)
        assert not signal.called


def test_mcp_unreadable_group_member_prevents_signal():
    root = _owner_snapshot_row(TEST_ROOT, TEST_INIT, TEST_ROOT, TEST_ROOT)
    child = _owner_snapshot_row(TEST_CHILD, TEST_ROOT, TEST_ROOT, TEST_ROOT)
    child["argv_error"] = "AccessDenied"
    rows = {TEST_ROOT: root, TEST_CHILD: child}
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.reap_process_group_bounded") as signal:
        candidates = scan_configured_mcp_orphans(execute=True, snapshot_reader=lambda: rows,
            protected_reader=set, command_reader=dict,
            lane_classifier=lambda *_: ("LEAKED", False, False, "owner gone"))
    assert not signal.called
    assert any("argv unreadable" in item["evidence"] for item in candidates)


def test_mcp_context_only_procargs_error_stays_per_process():
    from types import SimpleNamespace

    def raise_mcp_context_only_procargs_error():
        try:
            raise PermissionError("argv denied")
        except PermissionError:
            raise SystemError("procargs read failed")

    output = SimpleNamespace(stdout=f"{TEST_ROOT} {TEST_INIT} {TEST_ROOT} 1\n"
                                    f"{TEST_CHILD} {TEST_INIT} {TEST_CHILD} 1\n")
    bad = SimpleNamespace(cmdline=raise_mcp_context_only_procargs_error)
    good = SimpleNamespace(cmdline=lambda: ["fixture"])
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run", return_value=output), \
         patch("spendguard.manage.token_operations.mcp_orphan_inventory.psutil.Process",
               side_effect=[bad, good]):
        rows = read_mcp_process_snapshot()
    assert rows[TEST_ROOT]["argv"] == []
    assert "procargs read failed" in rows[TEST_ROOT]["argv_error"]
    assert rows[TEST_CHILD]["argv"] == ["fixture"]
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.reap_process_group_bounded") as signal:
        candidates = scan_configured_mcp_orphans(execute=True, snapshot_reader=lambda: rows,
            protected_reader=set, command_reader=dict,
            lane_classifier=lambda *_: ("LEAKED", False, False, "owner gone"))
    assert any(item["root_pid"] == TEST_ROOT and item["verdict"] == "UNDETERMINED"
               for item in candidates)
    assert all(call.args[0] != TEST_ROOT for call in signal.call_args_list)


def test_mcp_context_only_gone_process_does_not_hide_other_rows():
    from types import SimpleNamespace
    import psutil

    def raise_mcp_context_only_gone_error():
        try:
            raise psutil.NoSuchProcess(TEST_ROOT)
        except psutil.NoSuchProcess:
            raise SystemError("procargs read failed")

    output = SimpleNamespace(stdout=f"{TEST_ROOT} {TEST_INIT} {TEST_ROOT} 1\n"
                                    f"{TEST_CHILD} {TEST_INIT} {TEST_CHILD} 1\n")
    gone = SimpleNamespace(cmdline=raise_mcp_context_only_gone_error)
    good = SimpleNamespace(cmdline=lambda: ["fixture"])
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run", return_value=output), \
         patch("spendguard.manage.token_operations.mcp_orphan_inventory.psutil.Process",
               side_effect=[gone, good]):
        rows = read_mcp_process_snapshot()
    assert set(rows) == {TEST_CHILD}
    assert rows[TEST_CHILD]["argv"] == ["fixture"]


if __name__ == "__main__":
    test_mcp_live_owner_is_never_a_leak()
    test_mcp_reparented_tree_requires_decisive_peer_proof()
    test_mcp_live_session_prevents_reaping_even_if_peer_is_gone()
    test_mcp_inventory_never_signals_live_and_reaps_proven_leak()
    test_mcp_snapshot_preserves_kernel_argv_and_reports_unreadable()
    test_lane_recheck_ignores_rss_changes_but_rejects_identity_changes()
    test_lane_recheck_missing_process_tool_never_signals()
    test_mcp_snapshot_gone_and_unknown_processes_are_safe()
    test_mcp_unreadable_group_member_prevents_signal()
    test_mcp_context_only_procargs_error_stays_per_process()
    test_mcp_context_only_gone_process_does_not_hide_other_rows()
    print("OK test_mcp_orphan_owner_snapshot")
