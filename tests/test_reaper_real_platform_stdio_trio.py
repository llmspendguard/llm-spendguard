"""Exercise actual pipe ownership and scoped reaping on the host platform."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reaper-real-platform-stdio-trio-", enabled=__name__ == "__main__")
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from spendguard.manage.token_operations.mcp_orphan_inventory import scan_configured_mcp_orphans

STDIO_SERVER_CODE = "import signal,sys; print('ready', flush=True); sys.stdin.read(); signal.pause()"
STDIO_HOLDER_CODE = "import signal; print('ready', flush=True); signal.pause()"
STDIO_OWNER_CODE = '''import os,subprocess,sys
r,w=os.pipe()
server=subprocess.Popen([sys.executable,"-c",sys.argv[1]],stdin=r,stdout=subprocess.PIPE,start_new_session=True,text=True)
os.close(r)
assert server.stdout.readline().strip() == "ready"
print(server.pid,flush=True)
if sys.argv[2] == "third":
 holder=subprocess.Popen([sys.executable,"-c",sys.argv[3]],pass_fds=(w,),stdout=subprocess.PIPE,text=True)
 assert holder.stdout.readline().strip() == "ready"
 print(holder.pid,flush=True)
sys.stdin.readline()
os.close(w)
'''


def stdio_assert_verdict(scan, pid, expected):
    candidates = scan()
    found = next((item for item in candidates if item["root_pid"] == pid), None)
    assert found and found["verdict"] == expected, f"{pid}: expected {expected}, got {found}"
    return found


def stdio_sandbox_denial(error):
    return (os.environ.get("CODEX_SANDBOX") == "seatbelt"
            and isinstance(error, PermissionError) and error.errno == errno.EPERM)


def test_real_platform_stdio_controls():
    spawned = set()
    owners = []
    with tempfile.TemporaryDirectory() as temp_home:
        Path(temp_home, "config.toml").write_text('[mcp_servers.control]\ncommand = ' + json.dumps(sys.executable)
            + '\nargs = ' + json.dumps(["-c", STDIO_SERVER_CODE]) + '\n')
        previous = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = temp_home
        try:
            servers = []
            for kind in ("live", "leaked", "third"):
                owner = subprocess.Popen([sys.executable, "-c", STDIO_OWNER_CODE, STDIO_SERVER_CODE, kind, STDIO_HOLDER_CODE],
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                owners.append(owner)
                spawned.add(owner.pid)
                server = int(owner.stdout.readline())
                spawned.add(server)
                servers.append(server)
                if kind == "third":
                    spawned.add(int(owner.stdout.readline()))
            owners[1].stdin.close()
            owners[1].wait()
            owners[2].stdin.close()
            owners[2].wait()

            def allowed_spawned_pid(pid):
                return pid in spawned

            def scan(execute=False):
                return scan_configured_mcp_orphans(execute=execute, protected_reader=lambda: set(),
                                                    candidate_guard=allowed_spawned_pid)
            try:
                stdio_assert_verdict(scan, servers[0], "LIVE")
                stdio_assert_verdict(scan, servers[1], "LEAKED")
                stdio_assert_verdict(scan, servers[2], "LIVE")
                os.kill(servers[1], 0)
                result = scan(execute=True)
            except PermissionError as error:
                if stdio_sandbox_denial(error):
                    print(f"SKIP real-platform stdio trio: sandbox EPERM ({error})")
                    return
                raise
            leak = next(item for item in result if item["root_pid"] == servers[1])
            assert leak["killed"], leak
            for pid in (servers[0], servers[2]):
                os.kill(pid, 0)
        finally:
            if previous is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = previous
            for owner in owners:
                if owner.poll() is None:
                    assert owner.pid in spawned
                    owner.terminate()
                owner.wait()
            for pid in spawned:
                try:
                    assert pid in spawned
                    os.kill(pid, 15)
                except ProcessLookupError:
                    pass


if __name__ == "__main__":
    test_real_platform_stdio_controls()
    print("OK real-platform stdio trio")
