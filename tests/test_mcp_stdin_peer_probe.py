"""macOS lsof PIPE endpoint evidence keeps live trees and identifies absent peers."""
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
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run", run_fixture):
        probe = make_mcp_stdin_peer_probe()
        assert probe(PEER_ROOT_PID, {PEER_ROOT_PID})[0] is True
        assert probe(PEER_ROOT_PID, {PEER_ROOT_PID, PEER_OWNER_PID})[0] is False


def test_mcp_peer_probe_without_owner_rows():
    def run_fixture(argv, **_kwargs):
        return CompletedProcess(argv, 0, PEER_STDIN_SAMPLE, "")
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run", run_fixture):
        assert make_mcp_stdin_peer_probe()(PEER_ROOT_PID, {PEER_ROOT_PID})[0] is False


def test_mcp_peer_probe_failure_keeps_tree():
    def failed_scan(argv, **_kwargs):
        raise TimeoutExpired(argv, 1)
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run", failed_scan):
        assert make_mcp_stdin_peer_probe()(PEER_ROOT_PID, {PEER_ROOT_PID})[0] is None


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
test_darwin_closed_pipe_peer_is_not_alive()
print("OK test_mcp_stdin_peer_probe")
