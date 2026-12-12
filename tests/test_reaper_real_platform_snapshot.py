"""Real-platform ps inventory guard; sandbox syscall denial is explicitly reported."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reaper-real-platform-snapshot-")
import errno
import os
import subprocess
import sys

from spendguard.manage.token_operations.mcp_orphan_inventory import read_mcp_process_snapshot


def test_real_platform_snapshot_child_identity():
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
                             start_new_session=True)
    try:
        try:
            rows = read_mcp_process_snapshot()
        except PermissionError as error:
            if os.environ.get("CODEX_SANDBOX") == "seatbelt" and error.errno in (errno.EPERM, errno.EACCES):
                print(f"SKIP real-platform snapshot: sandbox denied ps ({error})")
                return
            raise
        assert rows[child.pid]["ppid"] == os.getpid()
        assert rows[child.pid]["pgid"] == child.pid
    finally:
        child.stdin.close()
        child.wait()


test_real_platform_snapshot_child_identity()
print("OK real-platform snapshot guard completed")
