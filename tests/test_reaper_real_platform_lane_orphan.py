"""Exercise persisted lane provenance against an actual shell-rooted orphan."""
import errno
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import config
from spendguard.manage.token_operations.lane_orphan_provenance import LANE_PROVENANCE_DIRECTORY
from spendguard.manage.token_operations.mcp_orphan_inventory import scan_configured_mcp_orphans

LANE_ORPHAN_TIMEOUT_SECONDS = 15
LANE_ORPHAN_POLL_SECONDS = 0.1
LANE_CHILD_SLEEP_SECONDS = 120
LANE_OWNER_PROGRAM = '''import subprocess,sys
from spendguard.manage.token_operations.lane_orphan_provenance import record_owned_lane_group
child=subprocess.Popen([sys.argv[1],"-c",'sleep "$1" & echo $!; wait',"lane",sys.argv[2]],start_new_session=True,stdout=subprocess.PIPE,text=True)
record_owned_lane_group(child,"platform-test",None)
print(child.pid, child.stdout.readline().strip(),flush=True)
'''



def test_real_platform_recorded_lane_orphan():
    with tempfile.TemporaryDirectory() as home:
        previous_home = config.HOME
        config.HOME = Path(home)
        env = dict(os.environ, SPENDGUARD_HOME=home)
        owner = subprocess.Popen([sys.executable, "-c", LANE_OWNER_PROGRAM, "/bin/sh",
                                  str(LANE_CHILD_SLEEP_SECONDS)], stdout=subprocess.PIPE, text=True, env=env)
        spawned = {owner.pid}
        try:
            line = owner.stdout.readline()
            owner.wait()
            assert owner.returncode == 0 and line, line
            group, *children = map(int, line.split())
            assert children
            spawned.update([group, *children])
            record = Path(home) / LANE_PROVENANCE_DIRECTORY / f"{group}.json"
            assert record.exists()

            def allowed_lane_pid(pid):
                return pid in spawned

            def scan_lane(execute=False):
                return scan_configured_mcp_orphans(execute=execute, protected_reader=lambda: set(),
                    command_reader=lambda: {}, candidate_guard=allowed_lane_pid)

            try:
                deadline = time.monotonic() + LANE_ORPHAN_TIMEOUT_SECONDS
                found = None
                while time.monotonic() < deadline:
                    found = next((x for x in scan_lane() if x["root_pid"] == group), None)
                    if found and found["verdict"] == "LEAKED":
                        break
                    time.sleep(LANE_ORPHAN_POLL_SECONDS)
                assert found and found["verdict"] == "LEAKED", found
                found = next(x for x in scan_lane(execute=True) if x["root_pid"] == group)
                assert found["killed"], found
                scan_lane()
                assert not record.exists()
            except PermissionError as error:
                if os.environ.get("CODEX_SANDBOX") == "seatbelt" and error.errno == errno.EPERM:
                    print(f"SKIP real-platform lane orphan: sandbox EPERM ({error})")
                    return
                raise
        finally:
            config.HOME = previous_home
            if owner.poll() is None:
                assert owner.pid in spawned
                owner.terminate()
                owner.wait()
            for pid in spawned - {owner.pid}:
                try:
                    assert pid in spawned
                    os.kill(pid, 15)
                except ProcessLookupError:
                    pass


if __name__ == "__main__":
    test_real_platform_recorded_lane_orphan()
    print("OK real-platform lane orphan")
