"""Conservative census of configured MCP process trees using owner-side process facts."""
import os
import select
import subprocess
import sys
from pathlib import Path

import psutil

from ...store.configuration import warn_once
from ...store.configuration.codex_mcp_configuration import read_codex_mcp_configuration
from .lane_orphan_provenance import classify_lane_orphan_provenance, sweep_stale_lane_group_records
from .owner_liveness import foreign_process_error_origin
from .process_group_reaper import reap_process_group_bounded

MCP_INVENTORY_COMMAND_TIMEOUT_S = 10
MCP_REAP_GRACE_S = 5
MCP_REAP_POLL_S = 0.05
MCP_INIT_PID = 1
MCP_PROC_ROOT = Path("/proc")
MCP_STDIN_DESCRIPTOR = "0"
MCP_POLL_IMMEDIATE_MS = 0
MCP_VERDICTS = ("LIVE", "LEAKED", "UNDETERMINED")
MCP_PS_FIELDS = {"darwin": "pid=,ppid=,pgid=,rss=",
                 "linux": "pid=,ppid=,pgid=,rss="}


def read_mcp_process_snapshot():
    """Return a single ps snapshot; malformed or unavailable output is a named error."""
    fields_for_platform = MCP_PS_FIELDS.get(sys.platform)
    if fields_for_platform is None:
        raise ValueError(f"unsupported ps platform: {sys.platform}")
    result = subprocess.run(["ps", "-ww", "-U", str(os.getuid()), "-o", fields_for_platform],
                            check=True, capture_output=True, text=True, timeout=MCP_INVENTORY_COMMAND_TIMEOUT_S)
    rows = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 4:
            raise ValueError(f"invalid ps row: {line!r}")
        pid, ppid, pgid, rss = map(int, fields)
        try:
            argv = psutil.Process(pid).cmdline()
            argv_error = None if argv else "empty argv (process may be a zombie)"
        except psutil.NoSuchProcess:
            continue
        except (psutil.Error, OSError, SystemError) as exc:
            # A process exiting during psutil's procargs read can leave errno in context only.
            underlying_error = foreign_process_error_origin(exc)
            if isinstance(underlying_error, psutil.NoSuchProcess):
                continue
            if isinstance(exc, SystemError) and not isinstance(underlying_error, (psutil.Error, OSError)):
                raise
            argv = []
            argv_error = f"{type(exc).__name__}: {exc}"
            if underlying_error is not None:
                argv_error += f" (underlying: {type(underlying_error).__name__}: {underlying_error})"
        rows[pid] = {"pid": pid, "ppid": ppid, "pgid": pgid, "sid": 0, "rss": rss,
                     "argv": argv, "argv_error": argv_error}
    return rows


def read_mcp_launchd_job_pids():
    """Return protected launchd job leaders, failing closed if inventory is unavailable."""
    from ...platform.host_scheduler_boundary import (HostSchedulerExecutionRefused, host_scheduler_redirect,
                                                    run_host_scheduler_command)
    if host_scheduler_redirect() is not None:
        raise HostSchedulerExecutionRefused(
            "MCP launchd inventory unavailable under redirect: inject protected_reader into "
            "scan_configured_mcp_orphans or inventory_reader into reap_orphaned_warm_servers")
    output = run_host_scheduler_command("launchctl", "list", check=True, capture_output=True, text=True,
                            timeout=MCP_INVENTORY_COMMAND_TIMEOUT_S).stdout.splitlines()
    if not output or output[0].split() != ["PID", "Status", "Label"]:
        raise ValueError("unexpected launchctl list header")
    return {int(parts[0]) for line in output[1:] if (parts := line.split(None, 2)) and parts[0] != "-"}


def parse_mcp_lsof_fields(output):
    """Parse lsof's fixed process and file field records without dropping records."""
    records = []
    pid = None
    current = None
    for line in output.splitlines():
        if not line:
            continue
        key, value = line[0], line[1:]
        if key == "p":
            pid = int(value)
            current = None
        elif key == "f":
            if pid is None:
                raise ValueError("lsof file without process")
            current = {"pid": pid, "fd": value}
            records.append(current)
        elif key in ("t", "d", "n", "a"):
            if current is None:
                raise ValueError("lsof file field without file")
            current[key] = value
    return records


def probe_linux_mcp_stdin_peer(root_pid, member_pids):
    """Poll the anonymous stdin pipe without consuming its data."""
    try:
        endpoint = MCP_PROC_ROOT / str(root_pid) / "fd" / MCP_STDIN_DESCRIPTOR
        identity = os.readlink(endpoint)
        if not (identity.startswith("pipe:[") and identity.endswith("]")):
            return None, "stdin is not a uniquely identified pipe"
        descriptor = os.open(endpoint, os.O_RDONLY | os.O_NONBLOCK)
        try:
            if os.fstat(descriptor).st_ino != int(identity[6:-1]) or os.readlink(endpoint) != identity:
                return None, "stdin pipe changed during probe"
            poller = select.poll()
            poller.register(descriptor, select.POLLIN)
            events = poller.poll(MCP_POLL_IMMEDIATE_MS)
            flags = 0
            for _, event in events:
                flags |= event
            if flags & (select.POLLERR | select.POLLNVAL):
                return None, f"stdin pipe poll failed: events {flags}"
            if flags & select.POLLHUP:
                return False, "stdin pipe has no writers (POLLHUP)"
            return True, "stdin pipe has a writer (holder unidentified)"
        finally:
            os.close(descriptor)
    except (OSError, ValueError) as exc:
        return None, f"proc stdin poll unavailable for pid {root_pid}: {exc}"


def make_mcp_stdin_peer_probe():
    """Capture one machine-wide endpoint scan for a census; failures keep trees safe."""
    if sys.platform.startswith("linux"):
        return probe_linux_mcp_stdin_peer
    try:
        scan = subprocess.run(["lsof", "-n", "-F", "pftdina"], check=True, capture_output=True,
                              text=True, timeout=MCP_INVENTORY_COMMAND_TIMEOUT_S)
        if scan.stderr.strip():
            raise ValueError(f"lsof endpoint scan reported: {scan.stderr.strip()}")
        endpoints = parse_mcp_lsof_fields(scan.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        endpoints = None
        scan_error = str(exc)

    def probe_mcp_peer_from_scan(root_pid, member_pids):
        if endpoints is None:
            return None, f"lsof endpoint scan unavailable: {scan_error}"
        try:
            result = subprocess.run(["lsof", "-p", str(root_pid), "-a", "-d", "0", "-F", "pftdin"],
                                    check=True, capture_output=True, text=True,
                                    timeout=MCP_INVENTORY_COMMAND_TIMEOUT_S)
            if result.stderr.strip():
                raise ValueError(f"lsof stdin probe reported: {result.stderr.strip()}")
            stdin_rows = parse_mcp_lsof_fields(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return None, f"lsof stdin probe unavailable: {exc}"
        stdin = [row for row in stdin_rows if row["pid"] == root_pid and row["fd"] == "0"]
        if len(stdin) != 1 or stdin[0].get("t") != "PIPE":
            return None, "stdin is not a uniquely identified pipe"
        peer = stdin[0].get("n", "")
        if sys.platform == "darwin" and not peer:
            return False, "Darwin stdin pipe has no peer: write end closed"
        if sys.platform.startswith("linux") and peer.startswith("pipe:[") and peer.endswith("]"):
            external = [row for row in endpoints if row.get("n") == peer and row["pid"] not in member_pids]
            if any("a" not in row for row in external):
                return None, "stdin pipe access mode unavailable"
            holders = sorted({row["pid"] for row in external if row["a"] in ("w", "u")})
            return bool(holders), f"stdin pipe external writers: {holders}"
        if not peer.startswith("->") or not peer[2:]:
            return None, "stdin pipe peer address unavailable"
        holders = sorted({row["pid"] for row in endpoints if row.get("t") == "PIPE"
                          and row.get("d") == peer[2:] and row["pid"] not in member_pids})
        if holders:
            return True, f"stdin pipe peer held by pids {holders}"
        return False, "no external process holds stdin pipe peer"

    return probe_mcp_peer_from_scan


def probe_mcp_stdin_peer(root_pid, member_pids):
    """Probe a tree independently, including a fresh machine-wide endpoint scan."""
    return make_mcp_stdin_peer_probe()(root_pid, member_pids)


def read_configured_mcp_commands():
    """Include disabled stdio servers: previously launched processes may still leak."""
    servers, _ = read_codex_mcp_configuration()
    return {name: list(server.argv) for name, server in servers.items() if server.transport == "stdio"}


def mcp_tree_members(root_pid, rows):
    members = {root_pid}
    while True:
        descendants = {pid for pid, row in rows.items() if row["ppid"] in members}
        expanded = members | descendants
        if expanded == members:
            return members
        members = expanded


def classify_mcp_owner_tree(root_pid, rows, peer_probe=probe_mcp_stdin_peer):
    """Classify only mechanical ownership facts; uncertainty never authorizes a signal."""
    root = rows[root_pid]
    members = mcp_tree_members(root_pid, rows)
    owner = root["ppid"]
    session_owners = {root["sid"], root["pgid"]} - members - {MCP_INIT_PID, 0}
    session_alive = bool(session_owners & rows.keys())
    if owner != MCP_INIT_PID:
        if owner in rows:
            return "LIVE", True, session_alive, "owner parent and its ancestry are alive in the process snapshot"
        return "UNDETERMINED", None, session_alive, "parent absent from snapshot without reparenting"
    if session_alive:
        return "UNDETERMINED", False, True, "external session or process-group leader is alive"
    peer_alive, evidence = peer_probe(root_pid, members)
    if peer_alive is True:
        return "LIVE", False, False, evidence
    if peer_alive is False:
        return "LEAKED", False, False, evidence
    return "UNDETERMINED", False, False, evidence


def recheck_and_reap_mcp_candidate(candidate, row, ancestry, is_lane, snapshot_reader, protected_reader,
                                   candidate_guard, lane_classifier, recheck_peer_probe):
    """Recheck ownership and containment immediately before signalling a proven leak."""
    pid = candidate["root_pid"]
    try:
        latest = snapshot_reader()
        latest_protected = protected_reader()
    except (OSError, ValueError, subprocess.SubprocessError, ImportError) as exc:
        candidate["verdict"] = "UNDETERMINED"
        candidate["evidence"] += f"; recheck unavailable: {type(exc).__name__}: {exc}"
        return
    fresh = latest.get(pid)
    if (fresh is None or {key: value for key, value in fresh.items() if key != "rss"}
            != {key: value for key, value in row.items() if key != "rss"}
            or pid in latest_protected or pid in ancestry
            or (candidate_guard is not None and not candidate_guard(pid))):
        candidate["evidence"] += "; changed or protected before signalling"
        return
    latest_members = mcp_tree_members(pid, latest)
    group_members = {p for p, value in latest.items() if value["pgid"] == row["pgid"]}
    fresh_classification = (lane_classifier(pid, latest, latest_members) if is_lane
                            else classify_mcp_owner_tree(pid, latest, recheck_peer_probe))
    fresh_verdict = fresh_classification[0] if fresh_classification else "UNDETERMINED"
    if (fresh_verdict == "LEAKED" and group_members and group_members <= latest_members
            and all(not latest[member].get("argv_error") for member in group_members)
            and not (group_members & (ancestry | latest_protected))
            and (candidate_guard is None or all(candidate_guard(member) for member in group_members))):
        candidate["killed"] = reap_process_group_bounded(
            row["pgid"], MCP_REAP_GRACE_S, MCP_REAP_GRACE_S, MCP_REAP_POLL_S,
            "MCP orphan reap", emit_warning=warn_once)
        candidate["kill_failed"] = not candidate["killed"]
    else:
        candidate["evidence"] += "; recheck or group containment failed"


def classify_lane_orphan_provenance_against_execution_journals(pid, rows, members):
    """The lane verdict, where a record written before owning-journal recording is matched to its journal.

    The classifier cannot import the journal without an import cycle, so the sweep describes the store to it.
    """
    from . import execution_journal
    journal_store = {"root": execution_journal.durable_execution_store_root(),
                     "state_filename": execution_journal.EXECUTION_STATE_FILENAME,
                     "terminal_states": list(execution_journal.EXECUTION_TERMINAL_STATES)}
    return classify_lane_orphan_provenance(pid, rows, members, journal_store=journal_store)


def scan_configured_mcp_orphans(*, execute=False, snapshot_reader=read_mcp_process_snapshot,
                                protected_reader=read_mcp_launchd_job_pids,
                                peer_probe=probe_mcp_stdin_peer, command_reader=read_configured_mcp_commands,
                                candidate_guard=None,
                                lane_classifier=classify_lane_orphan_provenance_against_execution_journals,
                                sections=None):
    """Inventory every configured MCP tree, and safely reap only independently proven leaks."""
    from ...manage.token_operations.mcp_launcher_identity import configured_mcp_argv_matches
    candidates = []
    roots = []
    section_rows = {}
    configured_pids = set()
    for section_name in ("configured_mcp", "lane_orphans"):
        try:
            rows = snapshot_reader()
            protected = protected_reader()
            ancestry = set()
            cursor = os.getpid()
            while cursor in rows and cursor not in ancestry:
                ancestry.add(cursor)
                cursor = rows[cursor]["ppid"]
            if section_name == "configured_mcp":
                commands = command_reader()
                matches = {pid: name for pid, row in rows.items() for name, argv in commands.items()
                           if not row.get("argv_error") and configured_mcp_argv_matches(argv, row["argv"])}
                configured_pids = set(matches)
                section_roots = [(pid, name, False) for pid, name in matches.items()]
            else:
                sweep_stale_lane_group_records(rows)
                matches = {}
                section_roots = [(pid, "lane shell", True) for pid, row in rows.items()
                                 if row["ppid"] == MCP_INIT_PID and pid not in protected and pid not in ancestry
                                 and pid not in configured_pids]
            section_rows[section_name] = (rows, protected, ancestry, matches)
            roots.extend((section_name, *root) for root in section_roots)
        except (OSError, ValueError, subprocess.SubprocessError, ImportError) as exc:
            if sections is None:
                candidates.append({"server": section_name, "root_pid": None, "pgid": None,
                                   "member_pids": [], "rss": 0, "owner_pid": None,
                                   "owner_alive": None, "session_alive": None, "verdict": "UNDETERMINED",
                                   "evidence": f"{section_name} inventory unavailable: {type(exc).__name__}: {exc}",
                                   "killed": False})
            else:
                sections.append({"name": section_name, "status": "unavailable", "error": str(exc)})
        else:
            if sections is not None:
                sections.append({"name": section_name, "status": "ok",
                                 "argv_skips": {pid: row["argv_error"] for pid, row in rows.items()
                                                if row.get("argv_error")},
                                 **({"unattributed_ppid1_count": 0} if section_name == "lane_orphans" else {})})
    if peer_probe is probe_mcp_stdin_peer:
        peer_probe = make_mcp_stdin_peer_probe()
        recheck_peer_probe = probe_mcp_stdin_peer
    else:
        recheck_peer_probe = peer_probe
    for section_name, pid, name, is_lane in roots:
        rows, protected, ancestry, matches = section_rows[section_name]
        row = rows[pid]
        if (pid in protected or pid in ancestry or row["ppid"] in matches
                or (candidate_guard is not None and not candidate_guard(pid))):
            continue
        members = mcp_tree_members(pid, rows)
        unreadable = {member: rows[member]["argv_error"] for member in members
                      if rows[member].get("argv_error")}
        classification = (("UNDETERMINED", None, None, f"argv unreadable: {unreadable}")
                          if unreadable else
                          lane_classifier(pid, rows, members) if is_lane
                          else classify_mcp_owner_tree(pid, rows, peer_probe))
        if classification is None:
            if is_lane and sections is not None:
                next(section for section in sections if section["name"] == section_name)["unattributed_ppid1_count"] += 1
            continue
        verdict, owner_alive, session_alive, evidence = classification
        candidate = {"server": name, "root_pid": pid, "pgid": row["pgid"], "member_pids": sorted(members),
                     "rss": sum(rows[member]["rss"] for member in members), "owner_pid": row["ppid"],
                     "owner_alive": owner_alive, "session_alive": session_alive, "verdict": verdict,
                     "evidence": evidence, "killed": False}
        if execute and verdict == "LEAKED":
            recheck_and_reap_mcp_candidate(candidate, row, ancestry, is_lane, snapshot_reader, protected_reader,
                                           candidate_guard, lane_classifier, recheck_peer_probe)
        candidates.append(candidate)
    return candidates
