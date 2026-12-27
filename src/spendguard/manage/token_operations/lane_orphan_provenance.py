"""Mechanical provenance and owner facts for orphaned lane subprocess trees."""
import json
import subprocess
import tempfile
import os
import tarfile
from pathlib import Path

import psutil

from .owner_liveness import classify_recorded_owner_liveness, foreign_process_error_origin

LANE_INIT_PID = 1
LANE_CWD_PROBE_TIMEOUT_S = 10
LANE_OWNER_MARKER_ENV = "SPENDGUARD_LANE_OWNER"
LANE_PROVENANCE_DIRECTORY = "lane-process-groups"
LANE_JOURNAL_OWNED = "owned"
LANE_JOURNAL_NOT_OWNED = "not-owned"
LANE_JOURNAL_UNKNOWN = "unknown"
LANE_JOURNAL_OWNER_LIVENESS = {LANE_JOURNAL_OWNED: "alive", LANE_JOURNAL_UNKNOWN: "unknown"}


def record_owned_lane_group(child, lane, workdir, owning_journal=None):
    """Persist process identities before the owner can disappear."""
    from ... import config
    directory = config.HOME / LANE_PROVENANCE_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    owner = psutil.Process(os.getpid())
    record = {"pgid": child.pid, "root_pid": child.pid, "root_start_time": psutil.Process(child.pid).create_time(),
              "owner_pid": owner.pid, "owner_start_time": owner.create_time(), "psutil_version": psutil.__version__,
              "lane": lane, "workdir": str(workdir) if workdir is not None else None,
              "owning_journal": owning_journal}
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
    marker = process.environ().get(LANE_OWNER_MARKER_ENV)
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


def read_lane_group_journal_ownership(record):
    """Whether the group's owning journal is non-terminal and names its root, by pid and start time, as owner.

    Read-only and import-free of the journal: the launcher recorded the state path and its terminal states.
    Returns LANE_JOURNAL_OWNED, LANE_JOURNAL_NOT_OWNED, or LANE_JOURNAL_UNKNOWN when the state is unreadable.
    """
    journal = record.get("owning_journal")
    if not journal:
        return LANE_JOURNAL_NOT_OWNED
    try:
        from .delegate_execution_record_store import read_delegate_record_text
        state_path = Path(journal["state_path"])
        if not state_path.parent.is_dir():
            return LANE_JOURNAL_NOT_OWNED
        state = json.loads(read_delegate_record_text(state_path.parent, state_path.name))
    except FileNotFoundError:
        return LANE_JOURNAL_NOT_OWNED
    except (OSError, ValueError, KeyError, EOFError, tarfile.TarError):
        return LANE_JOURNAL_UNKNOWN
    owned = (state.get("state") not in journal["terminal_states"]
             and state.get("owner_pid") == record["root_pid"]
             and state.get("owner_birth") == record["root_start_time"])
    return LANE_JOURNAL_OWNED if owned else LANE_JOURNAL_NOT_OWNED


def read_lane_group_journal_store_ownership(record, journal_store):
    """Ownership of a group whose record predates owning-journal recording, searched across the journal store.

    `journal_store` names the store `root`, each execution's `state_filename`, and the `terminal_states`. The
    group is owned when any execution's state passes the same check as a recorded owning journal; otherwise an
    unreadable state or store leaves it unknown, and only a fully read store says it is not owned.
    """
    try:
        from .delegate_execution_record_store import list_delegate_record_directories
        state_paths = [directory / journal_store["state_filename"]
                       for directory in list_delegate_record_directories(journal_store["root"])
                       if directory.is_dir() and (directory / journal_store["state_filename"]).exists()]
    except (OSError, ValueError, KeyError, EOFError, tarfile.TarError):
        return LANE_JOURNAL_UNKNOWN
    verdicts = set()
    for state_path in state_paths:
        candidate = {"state_path": os.fspath(state_path), "terminal_states": list(journal_store["terminal_states"])}
        verdicts.add(read_lane_group_journal_ownership({**record, "owning_journal": candidate}))
        if LANE_JOURNAL_OWNED in verdicts:
            return LANE_JOURNAL_OWNED
    return LANE_JOURNAL_UNKNOWN if LANE_JOURNAL_UNKNOWN in verdicts else LANE_JOURNAL_NOT_OWNED


def read_lane_group_owner_journal_ownership(record, journal_store):
    """Ownership by the recorded owning journal, or by the store when the record predates the field.

    A record carrying the key, even as null, is authoritative; only one without it is matched against the store.
    """
    if journal_store is not None and "owning_journal" not in record:
        return read_lane_group_journal_store_ownership(record, journal_store)
    return read_lane_group_journal_ownership(record)


def classify_lane_group_owner_liveness(owner_pid, created, version, record, journal_store=None):
    """The recorded owner's liveness, where a still-running owning journal counts as a live owner.

    A detached worker outlives the launcher that recorded it by design, so a dead launcher is not a dead owner
    while the journal that adopted the worker is non-terminal and names it; an unreadable journal is unknown.
    """
    status = classify_recorded_owner_liveness(owner_pid, created, version)
    if status != "dead" or not record:
        return status
    return LANE_JOURNAL_OWNER_LIVENESS.get(read_lane_group_owner_journal_ownership(record, journal_store), status)


def classify_lane_orphan_provenance(pid, rows, members, provenance_reader=read_lane_process_provenance,
                                    journal_store=None):
    """Return a lane verdict, or None when no spendguard provenance is established."""
    try:
        record = read_recorded_lane_group(pid)
    except (psutil.Error, OSError):
        record = None
    if record:
        marker = json.dumps({"pid": record["owner_pid"], "create_time": record["owner_start_time"],
                             "psutil_version": record["psutil_version"]})
    else:
        try:
            marker, _ = provenance_reader(pid)
        except psutil.NoSuchProcess:
            return None
        except (psutil.Error, OSError, SystemError) as exc:
            # Keep a procargs access failure uncertain even when errno is implicit context.
            underlying_error = foreign_process_error_origin(exc)
            if isinstance(underlying_error, psutil.NoSuchProcess):
                return None
            if isinstance(exc, SystemError) and not isinstance(underlying_error, (psutil.Error, OSError)):
                raise
            return "UNDETERMINED", None, None, f"lane environment unreadable: {type(exc).__name__}: {exc}"
    if not marker:
        return None
    try:
        owner = json.loads(marker)
        owner_pid = int(owner["pid"])
        created = float(owner["create_time"])
        version = owner["psutil_version"]
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None
    owner_status = classify_lane_group_owner_liveness(owner_pid, created, version, record, journal_store)
    provenance = "recorded lane group" if record else "inherited lane owner marker"
    root = rows[pid]
    session_alive = bool(({root["sid"], root["pgid"]} - members - {LANE_INIT_PID, 0}) & rows.keys())
    if root["ppid"] != LANE_INIT_PID and root["ppid"] in rows:
        return "LIVE", True, session_alive, provenance + "; parent alive"
    if owner_status == "alive":
        return "LIVE", True, session_alive, provenance + "; recorded owner alive"
    if root["ppid"] != LANE_INIT_PID or session_alive or owner_status == "unknown":
        return "UNDETERMINED", None, session_alive, provenance + "; owner or session uncertain"
    return "LEAKED", False, False, provenance + "; parent and external session gone"
