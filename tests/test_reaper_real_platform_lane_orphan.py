"""Exercise lane provenance and scoped reaping against real reparented processes."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

import psutil

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import config
from spendguard.manage.token_operations.lane_orphan_provenance import (
    LANE_INIT_PID, LANE_OWNER_MARKER_ENV, record_owned_lane_group,
)
from spendguard.manage.token_operations.mcp_orphan_inventory import (
    read_mcp_process_snapshot, scan_configured_mcp_orphans,
)

LANE_TEST_TIMEOUT_SECONDS = 15
LANE_TEST_POLL_SECONDS = 0.1
LANE_TEST_CHILD_SECONDS = 120
LANE_TEST_NAME = "real-platform-test"
LANE_TEST_CHILD_PROGRAM = "import time,sys; time.sleep(float(sys.argv[1]))"
LANE_TEST_OWNER_PROGRAM = '''
import json, os, subprocess, sys
import psutil
from spendguard.manage.token_operations.lane_orphan_provenance import LANE_OWNER_MARKER_ENV
from spendguard.manage.token_operations.process_group_reaper import spawn_recorded_lane_process
mode, seconds, lane = sys.argv[1:]
if mode == "marker_dead":
    owner = psutil.Process(os.getpid())
    os.environ[LANE_OWNER_MARKER_ENV] = json.dumps({"pid": owner.pid, "create_time": owner.create_time(), "psutil_version": psutil.__version__})
command = [sys.executable, "-c", %r, seconds]
if mode == "recorded":
    child = spawn_recorded_lane_process(command, lane=lane, start_new_session=True,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
else:
    child = subprocess.Popen(command, start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, env=os.environ.copy())
print(child.pid, flush=True)
if mode == "recorded":
    sys.stdin.read()
''' % LANE_TEST_CHILD_PROGRAM


def await_lane_reparenting(pid):
    deadline = time.monotonic() + LANE_TEST_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if psutil.Process(pid).ppid() == LANE_INIT_PID:
            return
        time.sleep(LANE_TEST_POLL_SECONDS)
    raise AssertionError(f"process {pid} was not reparented to init")


def run_real_lane_scenario(mode, owner_alive):
    with tempfile.TemporaryDirectory() as home, patch.object(config, "HOME", Path(home)):
        env = dict(os.environ, SPENDGUARD_HOME=home)
        env.pop(LANE_OWNER_MARKER_ENV, None)
        if mode == "marker":
            marker_owner = psutil.Process(os.getpid())
            env[LANE_OWNER_MARKER_ENV] = json.dumps({"pid": marker_owner.pid,
                "create_time": marker_owner.create_time(), "psutil_version": psutil.__version__})
        owner = None
        pid = None
        try:
            spawn_mode = "marker_dead" if mode == "marker" and not owner_alive else mode
            owner = subprocess.Popen([sys.executable, "-c", LANE_TEST_OWNER_PROGRAM, spawn_mode,
                str(LANE_TEST_CHILD_SECONDS), LANE_TEST_NAME], env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, text=True)
            line = owner.stdout.readline()
            assert line, f"owner exited without reporting child: {owner.poll()}"
            pid = int(line)
            if mode == "recorded":
                owner.kill()
            owner.wait(timeout=LANE_TEST_TIMEOUT_SECONDS)
            await_lane_reparenting(pid)
            if mode == "recorded" and owner_alive:
                # The test process adopts ownership of the already recorded group.
                record_owned_lane_group(SimpleNamespace(pid=pid), LANE_TEST_NAME, None)

            observed = set()
            def scoped_lane_snapshot():
                rows = read_mcp_process_snapshot()
                scoped = {key: row for key, row in rows.items() if row["pgid"] == pid}
                assert all(row["pgid"] == pid for row in scoped.values())
                observed.update(scoped)
                return scoped

            sections = []
            candidates = scan_configured_mcp_orphans(execute=True, snapshot_reader=scoped_lane_snapshot,
                protected_reader=set, command_reader=dict, peer_probe=lambda *_: (None, "unused"),
                candidate_guard=lambda candidate: candidate in observed, sections=sections)
            assert observed == {pid}, observed
            lane_section = next(section for section in sections if section["name"] == "lane_orphans")
            if mode == "clean":
                assert candidates == [], candidates
                assert lane_section["unattributed_ppid1_count"] == 1, lane_section
            else:
                assert len(candidates) == 1 and candidates[0]["root_pid"] == pid, candidates
                expected = "LIVE" if owner_alive else "LEAKED"
                assert candidates[0]["verdict"] == expected, candidates
                assert candidates[0]["killed"] is (not owner_alive), candidates
        finally:
            if owner is not None and owner.poll() is None:
                owner.kill()
                owner.wait(timeout=LANE_TEST_TIMEOUT_SECONDS)
            if pid is not None:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def test_real_platform_lane_provenance():
    if os.environ.get("CODEX_SANDBOX") == "seatbelt":
        print("SKIP real-platform lane provenance: CODEX_SANDBOX=seatbelt")
        return False
    for mode, alive in (("clean", False), ("recorded", False), ("recorded", True),
                        ("marker", False), ("marker", True)):
        run_real_lane_scenario(mode, alive)
    return True


if __name__ == "__main__":
    if test_real_platform_lane_provenance():
        print("OK real-platform lane provenance")
