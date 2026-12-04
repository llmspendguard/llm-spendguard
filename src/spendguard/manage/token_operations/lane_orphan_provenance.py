"""Mechanical provenance and owner facts for orphaned lane subprocess trees."""
import json
import subprocess
import tempfile
import os
from pathlib import Path

import psutil

from ...lane_work_directories import ANTIGRAVITY_WORK_DIRECTORY_PREFIX
from ...lane_work_directories import CODEX_EXEC_WORK_DIRECTORY_PREFIX
from ...lane_work_directories import GROK_WORK_DIRECTORY_PREFIX
from ...lane_work_directories import KIMI_WORK_DIRECTORY_PREFIX
from ...lane_work_directories import SUBSCRIPTION_WORK_DIRECTORY_PREFIX
from ...lane_work_directories import ZCODE_WORK_DIRECTORY_PREFIX
from .owner_liveness import classify_recorded_owner_liveness

LANE_WORK_DIRECTORY_PREFIXES = (ANTIGRAVITY_WORK_DIRECTORY_PREFIX, CODEX_EXEC_WORK_DIRECTORY_PREFIX,
                                GROK_WORK_DIRECTORY_PREFIX, KIMI_WORK_DIRECTORY_PREFIX,
                                SUBSCRIPTION_WORK_DIRECTORY_PREFIX, ZCODE_WORK_DIRECTORY_PREFIX)
LANE_INIT_PID = 1
LANE_CWD_PROBE_TIMEOUT_S = 10
LANE_OWNER_MARKER_ENV = "SPENDGUARD_LANE_OWNER"
LANE_PROVENANCE_DIRECTORY = "lane-process-groups"


def record_owned_lane_group(child, lane, workdir):
    """Persist process identities before the owner can disappear."""
    from ... import config
    directory = config.HOME / LANE_PROVENANCE_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    owner = psutil.Process(os.getpid())
    record = {"pgid": child.pid, "root_pid": child.pid, "root_start_time": psutil.Process(child.pid).create_time(),
              "owner_pid": owner.pid, "owner_start_time": owner.create_time(), "psutil_version": psutil.__version__,
              "lane": lane, "workdir": str(workdir) if workdir is not None else None}
    path = directory / f"{child.pid}.json"
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as output:
        json.dump(record, output)
        temporary = output.name
    os.replace(temporary, path)


def read_recorded_lane_group(pid):
    """Read a recorded group only if its root identity still matches."""
    from ... import config
    path = config.HOME / LANE_PROVENANCE_DIRECTORY / f"{pid}.json"
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if record["root_pid"] != pid or psutil.Process(pid).create_time() != record["root_start_time"]:
        return None
    return record


def sweep_stale_lane_group_records(rows):
    """Remove records only when their recorded process group is absent from the snapshot."""
    from ... import config
    directory = config.HOME / LANE_PROVENANCE_DIRECTORY
    if not directory.exists():
        return
    groups = {row["pgid"] for row in rows.values()}
    for path in directory.glob("*.json"):
        record = json.loads(path.read_text())
        if record["pgid"] not in groups:
            path.unlink(missing_ok=True)


def read_lane_process_provenance(pid):
    """Read the inherited marker and working directory; inaccessible fields remain unknown."""
    process = psutil.Process(pid)
    try:
        marker = process.environ().get(LANE_OWNER_MARKER_ENV)
    except (psutil.Error, OSError):
        marker = None
    try:
        cwd = process.cwd()
    except (psutil.Error, OSError):
        try:
            output = subprocess.run(["lsof", "-n", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                                    capture_output=True, text=True, check=True,
                                    timeout=LANE_CWD_PROBE_TIMEOUT_S).stdout
            cwd = next((line[1:] for line in output.splitlines() if line.startswith("n")), None)
        except (OSError, subprocess.SubprocessError):
            cwd = None
    return marker, cwd


def classify_lane_orphan_provenance(pid, rows, members, provenance_reader=read_lane_process_provenance):
    """Return a lane verdict, or None when no spendguard provenance is established."""
    try:
        record = read_recorded_lane_group(pid)
        marker, cwd = provenance_reader(pid)
    except (psutil.Error, OSError):
        return "UNDETERMINED", None, None, "lane provenance unavailable"
    if record:
        marker = json.dumps({"pid": record["owner_pid"], "create_time": record["owner_start_time"],
                             "psutil_version": record["psutil_version"]})
    owner = None
    if marker:
        try:
            owner = json.loads(marker)
            owner_pid = int(owner["pid"])
            created = float(owner["create_time"])
            version = owner["psutil_version"]
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            return "UNDETERMINED", None, None, "invalid lane owner marker"
        owner_status = classify_recorded_owner_liveness(owner_pid, created, version)
        provenance = "inherited lane owner marker"
    elif (cwd and Path(cwd).is_relative_to(tempfile.gettempdir()) and
          any(part.startswith(LANE_WORK_DIRECTORY_PREFIXES) for part in
              Path(cwd).relative_to(tempfile.gettempdir()).parts)):
        owner_pid = rows[pid]["ppid"]
        owner_status = None
        provenance = "declared lane work directory prefix"
    else:
        return "UNDETERMINED", None, None, "no attributable lane provenance"
    root = rows[pid]
    session_alive = bool(({root["sid"], root["pgid"]} - members - {LANE_INIT_PID, 0}) & rows.keys())
    if root["ppid"] != LANE_INIT_PID and root["ppid"] in rows:
        return "LIVE", True, session_alive, provenance + "; parent alive"
    if owner_status == "alive":
        return "LIVE", True, session_alive, provenance + "; recorded owner alive"
    if root["ppid"] != LANE_INIT_PID or session_alive or owner_status == "unknown":
        return "UNDETERMINED", None, session_alive, provenance + "; owner or session uncertain"
    return "LEAKED", False, False, provenance + "; parent and external session gone"
