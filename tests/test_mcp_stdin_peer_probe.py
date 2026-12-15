"""macOS lsof PIPE endpoint evidence keeps live trees and identifies absent peers."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-mcp-stdin-peer-probe-")
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import patch

from spendguard.manage.token_operations.mcp_orphan_inventory import make_mcp_stdin_peer_probe

PEER_ROOT_PID = 3267
PEER_OWNER_PID = 89408
PEER_STDIN_SAMPLE = """p3267
f0
tPIPE
d0x5070e657567cc0c9
n->0xb1186dfb6d2c7de8
f1
tPIPE
d0xe8846354e171f7c1
n->0xbc2d4c504b7beca3
"""
PEER_OWNER_SAMPLE = """p89408
f38
tPIPE
d0xb1186dfb6d2c7de8
n->0x5070e657567cc0c9
"""


def test_mcp_peer_probe_lsof_fixture():
    def run_fixture(argv, **_kwargs):
        output = PEER_STDIN_SAMPLE if "-p" in argv else PEER_STDIN_SAMPLE + PEER_OWNER_SAMPLE
        return CompletedProcess(argv, 0, output, "")
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.sys.platform", "darwin"), patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run", run_fixture):
        probe = make_mcp_stdin_peer_probe()
        assert probe(PEER_ROOT_PID, {PEER_ROOT_PID})[0] is True
        assert probe(PEER_ROOT_PID, {PEER_ROOT_PID, PEER_OWNER_PID})[0] is False


def test_mcp_peer_probe_without_owner_rows():
    def run_fixture(argv, **_kwargs):
        return CompletedProcess(argv, 0, PEER_STDIN_SAMPLE, "")
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.sys.platform", "darwin"), patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run", run_fixture):
        assert make_mcp_stdin_peer_probe()(PEER_ROOT_PID, {PEER_ROOT_PID})[0] is False


def test_mcp_peer_probe_failure_keeps_tree():
    def failed_scan(argv, **_kwargs):
        raise TimeoutExpired(argv, 1)
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.sys.platform", "darwin"), patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run", failed_scan):
        assert make_mcp_stdin_peer_probe()(PEER_ROOT_PID, {PEER_ROOT_PID})[0] is None


def test_mcp_missing_lsof_is_undetermined():
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.sys.platform", "darwin"), \
            patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run",
                  side_effect=FileNotFoundError("lsof missing")):
        verdict, reason = make_mcp_stdin_peer_probe()(PEER_ROOT_PID, {PEER_ROOT_PID})
    assert verdict is None and "lsof missing" in reason


def test_darwin_closed_pipe_peer_is_not_alive():
    closed_pipe = "p3267\nf0\ntPIPE\nd0x5070e657567cc0c9\n"
    def run_closed_pipe(argv, **_kwargs):
        return CompletedProcess(argv, 0, closed_pipe, "")
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.sys.platform", "darwin"), \
            patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run", run_closed_pipe):
        assert make_mcp_stdin_peer_probe()(PEER_ROOT_PID, {PEER_ROOT_PID})[0] is False


test_mcp_peer_probe_lsof_fixture()
test_mcp_peer_probe_without_owner_rows()
test_mcp_peer_probe_failure_keeps_tree()
test_mcp_missing_lsof_is_undetermined()
test_darwin_closed_pipe_peer_is_not_alive()
print("OK test_mcp_stdin_peer_probe")


def test_linux_pipe_poll_ignores_unreadable_foreign_processes():
    import select
    from types import SimpleNamespace
    from unittest.mock import Mock
    from spendguard.manage.token_operations import mcp_orphan_inventory as inventory

    descriptor = PEER_OWNER_PID
    poller = Mock()
    poller.poll.return_value = [(descriptor, select.POLLHUP | select.POLLIN)]
    with patch.object(inventory.os, "readlink", return_value="pipe:[12345]"), \
            patch.object(inventory.os, "open", return_value=descriptor), \
            patch.object(inventory.os, "fstat", return_value=SimpleNamespace(st_ino=12345)), \
            patch.object(inventory.os, "close") as close, \
            patch.object(inventory.select, "poll", return_value=poller):
        assert inventory.probe_linux_mcp_stdin_peer(PEER_ROOT_PID, {PEER_ROOT_PID})[0] is False
        poller.poll.return_value = []
        assert inventory.probe_linux_mcp_stdin_peer(PEER_ROOT_PID, {PEER_ROOT_PID})[0] is True
        poller.poll.return_value = [(descriptor, select.POLLERR)]
        assert inventory.probe_linux_mcp_stdin_peer(PEER_ROOT_PID, {PEER_ROOT_PID})[0] is None
        assert close.call_count == 3


test_linux_pipe_poll_ignores_unreadable_foreign_processes()


def test_linux_pipe_poll_preserves_buffered_bytes():
    import os
    import sys
    from spendguard.manage.token_operations import mcp_orphan_inventory as inventory

    if not sys.platform.startswith("linux"):
        return
    reader, writer = os.pipe()
    original_stdin = os.dup(0)
    payload = b"buffered stdin"
    try:
        os.dup2(reader, 0)
        os.write(writer, payload)
        assert inventory.probe_linux_mcp_stdin_peer(os.getpid(), {os.getpid()})[0] is True
        os.close(writer)
        writer = None
        assert inventory.probe_linux_mcp_stdin_peer(os.getpid(), {os.getpid()})[0] is False
        assert os.read(reader, len(payload)) == payload
    finally:
        os.dup2(original_stdin, 0)
        os.close(original_stdin)
        os.close(reader)
        if writer is not None:
            os.close(writer)


test_linux_pipe_poll_preserves_buffered_bytes()
