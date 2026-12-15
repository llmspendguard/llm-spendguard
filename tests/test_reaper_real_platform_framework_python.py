"""Match a running venv interpreter to its configured command on the host."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reaper-real-platform-framework-python-")
import errno
import os
from pathlib import Path
import subprocess
import sys

from spendguard.manage.token_operations.mcp_launcher_identity import configured_mcp_argv_matches
from spendguard.manage.token_operations.mcp_orphan_inventory import read_mcp_process_snapshot

FRAMEWORK_SERVER_CODE = "import sys; sys.stdin.read()"


def test_real_platform_venv_interpreter_identity():
    interpreter = Path(sys.prefix) / "bin" / "python"
    assert (Path(sys.prefix) / "pyvenv.cfg").exists() and interpreter.exists(), "venv interpreter required"
    child = subprocess.Popen([str(interpreter), "-c", FRAMEWORK_SERVER_CODE], stdin=subprocess.PIPE,
                             start_new_session=True)
    spawned = {child.pid}
    try:
        try:
            rows = read_mcp_process_snapshot()
        except PermissionError as error:
            if os.environ.get("CODEX_SANDBOX") == "seatbelt" and error.errno == errno.EPERM:
                print(f"SKIP real-platform framework python: sandbox EPERM ({error})")
                return
            raise
        assert configured_mcp_argv_matches([str(interpreter), "-c", FRAMEWORK_SERVER_CODE], rows[child.pid]["argv"])
    finally:
        child.stdin.close()
        if child.poll() is None:
            assert child.pid in spawned
            child.terminate()
        child.wait()


if __name__ == "__main__":
    test_real_platform_venv_interpreter_identity()
    print("OK real-platform framework python")
