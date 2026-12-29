"""The UPDATE-PROPAGATION registry — make "every long-lived consumer is on the latest spendguard" observable AND
enforceable.

THE PROBLEM. A long-lived process loads spendguard's code into memory ONCE at startup and runs THAT code until it
restarts; a later `pip install` / PyPI release / green-pointer promotion does not touch an already-running process.
Measured 2026-10-10: pre-fix 7thsense daemons kept false-firing the codex "LOGGED OUT" toast for DAYS after the fix
shipped, because they had loaded the old `codex_exec` at startup. The spendguard MCP fleet already self-heals (it
checks `release.should_respawn()` and exits so its client respawns it onto the green commit) — but arbitrary consumers
(7thsense, honestreview, the drain, ad-hoc daemons) do not.

THE FIX, three parts, all built on `release.served_sha()` (the EXACT commit this process imported — frozen at import,
never a start-time guess):
  • register()      — each long-lived consumer records (pid, version, served_sha, cmdline) on its first LLM call /
                      daemon start, so we KNOW what code every running process is on.
  • running()       — the live fleet, each row flagged STALE when its served_sha != the green pointer.
  • restart_stale() — `launchctl kickstart -k` the stale launchd-MANAGED consumers (they respawn onto latest); the
                      unsupervised ones are returned as a loud WARN (we never kill a process we cannot bring back).
`spendguard deploy` calls restart_stale() after promoting; `spendguard fleet` shows running(); and
`release.exit_if_stale()` lets any daemon self-exit→respawn. $0, no LLM. Nothing here ever raises onto a call path."""
import atexit
import ast
import os
import hashlib
import json
import math
import pathlib
import plistlib
import shutil
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from xml.parsers.expat import ExpatError
from contextlib import closing

try:
    import fcntl
except ImportError:
    fcntl = None

from .. import config
from ..config import QUEUE_MANAGE_LAUNCHD_INTERVAL_S
from spendguard.platform import platform_accessors
from spendguard.platform.platform_accessors import sqlite_file_identity
from . import host_scheduler_boundary as host_scheduler
from . import fleet_job_failure_capture

_registered_pid = None                               # successful once-per-process register() guard, fork-safe by PID
_consumer_deregister_hook_pid = None
_consumer_registration_lock = threading.Lock()
_FLEET_PID_GONE = "gone"
_FLEET_PID_VERIFIED_LIVE = "verified_live"
_FLEET_PID_UNVERIFIABLE = "unverifiable"
ORPHAN_REAP_LAUNCHD_LABEL = "com.spendguard.codex-orphan-reap"
ORPHAN_REAP_LAUNCHD_INTERVAL_S = 900
ORPHAN_REAP_LOG_BASENAME = "codex-orphan-reap.log"
ORPHAN_REAP_BOUNDED_LOG_FLAG = "--bounded-log"
QUEUE_MANAGE_LAUNCHD_LABEL = "com.spendguard.queue-manage"
QUEUE_MANAGE_LOG_BASENAME = "queue-manage.log"
QUEUE_MANAGE_BOUNDED_LOG_FLAG = "--bounded-log"
LANE_LEAK_TRIPWIRE_LAUNCHD_LABEL = "com.spendguard.lane-leak-tripwire"
LANE_LEAK_TRIPWIRE_LAUNCHD_INTERVAL_S = 60 * 60
LANE_LEAK_TRIPWIRE_LOG_BASENAME = "lane-leak-tripwire.log"
LANE_LEAK_TRIPWIRE_BOUNDED_LOG_FLAG = "--bounded-log"
LEAK_CACHE_REFRESH_LAUNCHD_LABEL = "com.spendguard.leak-cache-refresh"
LEAK_CACHE_REFRESH_LOG_BASENAME = "leak-cache-refresh.log"
# Two opportunities per stale window, leaving time to recover from one failed pull.
LEAK_CACHE_REFRESH_INTERVAL_S = config.LEAK_CACHE_STALE_AFTER_SECONDS // 2
LEAK_CACHE_REFRESH_CALLABLE = (
    "spendguard.analyze.reconciliation.ledger_sync:run_periodic_leak_cache_refresh"
)
FLEET_CLI_MODULE = "spendguard"
FLEET_SECONDS_PER_HOUR = 60 * 60
FLEET_LOG_MAX_BYTES = 5 * 1024 * 1024
FLEET_LOG_KEEP = 1
FLEET_LOG_TRUNCATION_MARKER = "\n[record truncated to fleet log byte cap]\n"
FLEET_LAUNCHD_DIRECTORY_PARTS = ("Library", "LaunchAgents")
FLEET_LAUNCHD_PLIST_SUFFIX = ".plist"
ORPHAN_REAP_LAUNCHD_COMMAND_ARGUMENTS = ("reap-orphans", "--execute", "--json")
QUEUE_MANAGE_LAUNCHD_COMMAND_ARGUMENTS = ("queue-manage", "--execute", "--json")
LANE_LEAK_TRIPWIRE_LAUNCHD_COMMAND_ARGUMENTS = (
    "lane-leak-check", "--hours", str(LANE_LEAK_TRIPWIRE_LAUNCHD_INTERVAL_S / FLEET_SECONDS_PER_HOUR))
FLEET_LAUNCHD_OPERATION_TIMEOUT_S = 15
FLEET_TEST_ISOLATION_ENV = "SPENDGUARD_TEST_ISOLATED"
FLEET_WHICH_NO_INSTALLATIONS_EXIT_CODE = 1
FLEET_PIPX_INVENTORY_SOURCE = "pipx"
FLEET_PIPX_INVENTORY_COMMAND = ("pipx", "list", "--json")
FLEET_PIPX_HOME_ENV = "PIPX_HOME"
FLEET_SNAPSHOT_ATTEMPTS = 3
FLEET_SNAPSHOT_CHANGED = "consumer registry changed during read-only snapshot"
_INTERPRETER_REGISTRATION_TABLE = "registered_interpreters"
CONSUMER_TABLE_NAME = "consumers"
FLEET_RETIREMENT_TABLE = "fleet_retirement_audit"
# Retire immediately when the recorded process identity or installation is proven absent;
# retain the complete evidence indefinitely in the audit table.
FLEET_RETIRED_GONE_REASON = "process identity gone"
FLEET_RETIRED_INTERPRETER_REASON = "interpreter or environment missing"
FLEET_RETIRED_EXISTING_ROOT_REASON = "binary missing in existing root"
FLEET_RETIRED_RECORDED_FS_REASON = "missing root on recorded filesystem"
FLEET_RETIRED_TRUSTED_ROOT_REASON = "legacy missing root inside trusted boundary"
# The interpreter file itself is proven absent while the recorded-filesystem proofs do not
# apply. Safe to retire because a re-created environment registers itself again on its next
# gated run (register_enforcing_interpreter INSERT ... ON CONFLICT refreshes the same path).
FLEET_RETIRED_ABSENT_REREGISTRATION_REASON = (
    "interpreter absent; a re-created environment registers itself again on its next gated run")
# POSIX system temporary directory, independent of per-user TMPDIR.
FLEET_SYSTEM_TEMP_COMPONENT = "tmp"
FLEET_CONSUMER_PSUTIL_VERSION_INDEX = 9
CONSUMER_ROLE_COLUMN = "role"
CONSUMER_GATE_ENFORCING_COLUMN = "gate_enforcing"
CONSUMER_ROLE_UNSPECIFIED = "unspecified"
from .platform_accessors import (
    CONSUMER_ROLE_DAEMON,
    CONSUMER_ROLE_EPHEMERAL,
    FLEET_RESTARTS_ENABLED_DEFAULT,
    FLEET_RESTARTS_ENABLED_ENV,
    FLEET_RESTART_CONFIRM_TIMEOUT_DEFAULT_S,
    SUPERVISION_LAUNCHD,
    resolve_interpreter_retirement_candidate as interpreter_retirement_candidate,  # noqa: F401
    resolve_consumer_registered_here as consumer_registered_here,  # noqa: F401 (home re-export)
)
CONSUMER_SUPERVISION_MODE_COLUMN = "supervision_mode"
CONSUMER_SUPERVISION_REF_COLUMN = "supervision_ref"
LAUNCHD_SERVICE_NAME_ENV = "XPC_SERVICE_NAME"


def __getattr__(name):
    """Preserve the patchable psutil seam without requiring psutil at module import time."""
    if name != "psutil":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import psutil

    globals()[name] = psutil
    return psutil
FLEET_RESTART_FAILURE_KEY = "failed"
FLEET_RESTART_CONFIRMED_KEY = "confirmed"
FLEET_RESTART_REQUESTED_KEY = "restart-requested"
FLEET_RESTART_CONFIRM_POLL_INTERVAL_S = 0.5
CONSUMER_ROLE_PRECEDENCE = {
    CONSUMER_ROLE_UNSPECIFIED: 0,
    CONSUMER_ROLE_EPHEMERAL: 1,
    CONSUMER_ROLE_DAEMON: 2,
}
FLEET_RESTART_TRANSIENT_KEY = "transient"
FLEET_RESTART_TRANSIENT_EPHEMERAL_REASON = (
    "stale ephemeral one-shot — will exit on its own; not restarted"
)
SQLITE_TABLE_OBJECT_TYPE = "table"
_registration_failure = None


FLEET_INSTALL_COMMAND = "spendguard deploy"
FLEET_DECLARATION_ONLY_KEYS = frozenset({"ExitMeanings", "LogPath", "CheckCommand", "InstallCommand"})
_LANE_LEAK_TRIPWIRE_PATH_PARTS = ("scripts", "protected_lane_leak_tripwire.py")
_LANE_LEAK_TRIPWIRE_MODULE_NAME = "spendguard_protected_lane_leak_tripwire"


def load_protected_lane_tripwire_module():
    """Load the checkout-owned tripwire and its authoritative exit constants."""
    import importlib.util

    repository_root = pathlib.Path(__file__).resolve().parents[3]
    tripwire_path = repository_root.joinpath(*_LANE_LEAK_TRIPWIRE_PATH_PARTS)
    module_spec = importlib.util.spec_from_file_location(_LANE_LEAK_TRIPWIRE_MODULE_NAME, tripwire_path)
    if module_spec is None or module_spec.loader is None:
        raise RuntimeError(f"cannot load protected-lane tripwire from {tripwire_path}")
    tripwire_module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(tripwire_module)
    return tripwire_module


def protected_lane_exit_readiness_status(exit_code, tripwire):
    """Translate the tripwire contract into readiness evidence."""
    return {tripwire.CLEAN_EXIT: "PASS", tripwire.LEAK_EXIT: "FAIL",
            tripwire.INCONCLUSIVE_EXIT: "UNREVIEWED", tripwire.PROBE_FAILED_EXIT: "UNREVIEWED"}.get(
                exit_code, "UNREVIEWED")


def periodic_launchd_job_registry():
    """Package-owned periodic jobs installed by deploy; paths derive from this interpreter and configured home.

    The reaper writes through ``append_bounded_fleet_log_record``; launchd output goes to the null device so its
    append semantics cannot create a second unbounded log.
    """
    from . import protected_lane_outcomes

    tripwire = protected_lane_outcomes
    exit_meanings = {
        tripwire.LEAK_EXIT: "protected-lane leak found",
        tripwire.INCONCLUSIVE_EXIT: "inconclusive",
        tripwire.PROBE_FAILED_EXIT: "could not determine (probe failed)",
    }
    exit_meanings = {code: (protected_lane_exit_readiness_status(code, tripwire), detail)
                     for code, detail in exit_meanings.items()}
    spendguard_binary = pathlib.Path(sys.executable).with_name("spendguard")
    refresh_log_path = config.HOME / LEAK_CACHE_REFRESH_LOG_BASENAME
    orphan_log_path = config.HOME / ORPHAN_REAP_LOG_BASENAME
    queue_log_path = config.HOME / QUEUE_MANAGE_LOG_BASENAME
    lane_leak_log_path = config.HOME / LANE_LEAK_TRIPWIRE_LOG_BASENAME
    def launch_arguments(label, log_path, mode, target, *arguments):
        return [sys.executable, "-P", str(pathlib.Path(fleet_job_failure_capture.__file__).resolve()), label, str(log_path),
                mode, target, *arguments]

    refresh_arguments = launch_arguments(LEAK_CACHE_REFRESH_LAUNCHD_LABEL, refresh_log_path,
                                         "callable", LEAK_CACHE_REFRESH_CALLABLE)
    return tuple({"ExitMeanings": {}, "InstallCommand": FLEET_INSTALL_COMMAND, **job} for job in (
            {"Label": LEAK_CACHE_REFRESH_LAUNCHD_LABEL,
             "ProgramArguments": refresh_arguments, "LogPath": str(refresh_log_path),
             "CheckCommand": shlex.join(refresh_arguments),
             "RunAtLoad": True, "StartInterval": LEAK_CACHE_REFRESH_INTERVAL_S,
             "StandardErrorPath": os.devnull, "StandardOutPath": os.devnull},
            {"Label": ORPHAN_REAP_LAUNCHD_LABEL,
             "ProgramArguments": launch_arguments(ORPHAN_REAP_LAUNCHD_LABEL, orphan_log_path, "module",
                                  FLEET_CLI_MODULE, *ORPHAN_REAP_LAUNCHD_COMMAND_ARGUMENTS,
                                  ORPHAN_REAP_BOUNDED_LOG_FLAG, str(orphan_log_path)),
             "LogPath": str(orphan_log_path),
             "CheckCommand": shlex.join([str(spendguard_binary), *ORPHAN_REAP_LAUNCHD_COMMAND_ARGUMENTS]),
             "RunAtLoad": True, "StartInterval": ORPHAN_REAP_LAUNCHD_INTERVAL_S,
             "StandardErrorPath": os.devnull, "StandardOutPath": os.devnull},
            {"Label": QUEUE_MANAGE_LAUNCHD_LABEL,
             "ProgramArguments": launch_arguments(QUEUE_MANAGE_LAUNCHD_LABEL, queue_log_path, "module",
                                  FLEET_CLI_MODULE, *QUEUE_MANAGE_LAUNCHD_COMMAND_ARGUMENTS,
                                  QUEUE_MANAGE_BOUNDED_LOG_FLAG, str(queue_log_path)),
             "LogPath": str(queue_log_path),
             "CheckCommand": shlex.join([str(spendguard_binary), *QUEUE_MANAGE_LAUNCHD_COMMAND_ARGUMENTS]),
             "RunAtLoad": True, "StartInterval": QUEUE_MANAGE_LAUNCHD_INTERVAL_S,
             "StandardErrorPath": os.devnull, "StandardOutPath": os.devnull},
            {"Label": LANE_LEAK_TRIPWIRE_LAUNCHD_LABEL,
             "ProgramArguments": launch_arguments(LANE_LEAK_TRIPWIRE_LAUNCHD_LABEL, lane_leak_log_path, "module",
                                  FLEET_CLI_MODULE, *LANE_LEAK_TRIPWIRE_LAUNCHD_COMMAND_ARGUMENTS,
                                  LANE_LEAK_TRIPWIRE_BOUNDED_LOG_FLAG, str(lane_leak_log_path)),
             "ExitMeanings": exit_meanings, "LogPath": str(lane_leak_log_path),
             "CheckCommand": shlex.join([str(spendguard_binary), *LANE_LEAK_TRIPWIRE_LAUNCHD_COMMAND_ARGUMENTS]),
             "RunAtLoad": True, "StartInterval": LANE_LEAK_TRIPWIRE_LAUNCHD_INTERVAL_S,
             "StandardErrorPath": os.devnull, "StandardOutPath": os.devnull}))


def missing_leak_cache_refresh_job(health):
    """Return the declared cache-refresh job when its installation is absent."""
    return next((job for job in health["jobs"]
                 if job["label"] == LEAK_CACHE_REFRESH_LAUNCHD_LABEL
                 and job.get("installed") is False), None)


def append_bounded_fleet_log_record(log_path, record, max_bytes=FLEET_LOG_MAX_BYTES, keep=FLEET_LOG_KEEP):
    """Append one record while bounding the live log and retaining at most ``keep`` rotated generations."""
    path = pathlib.Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (record.rstrip("\n") + "\n").encode()
    if len(encoded) > max_bytes:
        marker = FLEET_LOG_TRUNCATION_MARKER.encode()
        encoded = encoded[:max(0, max_bytes - len(marker))] + marker[:max_bytes]
    try:
        current_size = path.stat().st_size
    except FileNotFoundError:
        current_size = 0
    if current_size + len(encoded) > max_bytes:
        for generation in range(keep, 0, -1):
            destination = path.with_name(f"{path.name}.{generation}")
            source = path if generation == 1 else path.with_name(f"{path.name}.{generation - 1}")
            if not source.exists():
                continue
            if destination.exists():
                destination.unlink()
            source.replace(destination)
    with path.open("ab") as stream:
        stream.write(encoded)


def install_periodic_launchd_fleet_jobs(*, authority=None, installed=None):
    """Idempotently install and kickstart every registered periodic fleet job on macOS."""
    if sys.platform != "darwin" or os.environ.get(FLEET_TEST_ISOLATION_ENV):
        return []
    host_scheduler.require_host_scheduler_authority(authority, interpreter=sys.executable)
    config.HOME.mkdir(parents=True, exist_ok=True)
    domain = "gui/%d" % os.getuid()
    if installed is None:
        installed = []
    for document in periodic_launchd_job_registry():
        path = host_scheduler.host_scheduler_path(document["Label"] + FLEET_LAUNCHD_PLIST_SUFFIX)
        encoded = plistlib.dumps({key: value for key, value in document.items() if key not in FLEET_DECLARATION_ONLY_KEYS})
        current = host_scheduler.read_host_scheduler_bytes_if_present(path)
        if current != encoded:
            host_scheduler.write_host_scheduler_bytes(path, encoded, authority, interpreter=sys.executable)
            if host_scheduler.host_scheduler_redirect() is not None:
                installed.append({"label": document["Label"], "path": str(path),
                                  "bootstrap_rc": None, "kickstart_rc": None,
                                  "error": "scheduler execution refused: redirect is active"})
                continue
            if current is not None:
                # launchd retains the loaded definition after a plist changes; bootstrap alone cannot update it.
                host_scheduler.run_host_scheduler_command("launchctl", "bootout", "%s/%s" % (domain, document["Label"]),
                               capture_output=True, text=True, timeout=FLEET_LAUNCHD_OPERATION_TIMEOUT_S)
        clean_report = None
        if document["Label"] == QUEUE_MANAGE_LAUNCHD_LABEL and current is None:
            from ..lane_queue import manage_queue_tick
            clean_report = manage_queue_tick(execute=True, process=False)
            if clean_report.get("error"):
                installed.append({"label": document["Label"], "path": str(path),
                                  "clean_only": clean_report, "install_skipped": True})
                continue
        bootstrap = host_scheduler.run_host_scheduler_command("launchctl", "bootstrap", domain, str(path), capture_output=True, text=True,
                                   timeout=FLEET_LAUNCHD_OPERATION_TIMEOUT_S)
        kickstart = host_scheduler.run_host_scheduler_command("launchctl", "kickstart", "%s/%s" % (domain, document["Label"]),
                                   capture_output=True, text=True, timeout=FLEET_LAUNCHD_OPERATION_TIMEOUT_S)
        installed.append({"label": document["Label"], "path": str(path),
                          "bootstrap_rc": bootstrap.returncode, "kickstart_rc": kickstart.returncode,
                          "clean_only": clean_report})
    return installed


def sqlite_snapshot_source_evidence(path):
    """Compare file identity and complete contents without treating reads as writes."""
    try:
        if not path.exists():
            return None
        identity = path.stat()
        return ((identity.st_dev, identity.st_ino, identity.st_size,
                 identity.st_mtime_ns, identity.st_ctime_ns), path.read_bytes())
    except FileNotFoundError:
        return None


def _fleet_db(read_only=False):
    """The fleet registry — a DEDICATED tiny db (NOT the spend.db money ledger, NOT lane_queue.db): one row per live
    consumer process, rewritten on register and pruned on read, so it never grows. WAL + a short busy timeout so many
    processes registering their OWN pid never contend. Never raises — a registry hiccup must not break a call."""
    p = str(config.HOME / "fleet.db")
    if read_only and pathlib.Path(p).exists():
        # Opening even mode=ro on a WAL registry can create persistent -shm/-wal
        # files. Reconstruct its complete committed snapshot in temporary storage
        # instead; preserve WAL and reject any source change during the copy.
        source_paths = (pathlib.Path(p), pathlib.Path(p + "-wal"))
        for snapshot_attempt in range(FLEET_SNAPSHOT_ATTEMPTS):
            source_snapshot = {path: sqlite_snapshot_source_evidence(path)
                               for path in source_paths}
            with tempfile.TemporaryDirectory() as registry_snapshot_directory:
                snapshot_path = pathlib.Path(registry_snapshot_directory) / pathlib.Path(p).name
                for source_path, evidence in source_snapshot.items():
                    if evidence is not None:
                        (snapshot_path.parent / source_path.name).write_bytes(evidence[1])
                if any(sqlite_snapshot_source_evidence(path) != evidence
                       for path, evidence in source_snapshot.items()):
                    continue
                with closing(sqlite3.connect(str(snapshot_path))) as snapshot_connection:
                    snapshot_connection.execute("PRAGMA query_only=ON")
                    snapshot_connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
                    snapshot_memory = sqlite3.connect(":memory:")
                    try:
                        snapshot_connection.backup(snapshot_memory)
                    except Exception:
                        snapshot_memory.close()
                        raise
                return snapshot_memory
        raise RuntimeError(FLEET_SNAPSHOT_CHANGED)
    if read_only:
        p = ":memory:"
    else:
        # Registration can precede every other state writer during gate startup.
        # Own this parent at the write seam, never during config import or reads.
        pathlib.Path(p).parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p, timeout=5)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=5000")
    c.execute(f"""CREATE TABLE IF NOT EXISTS consumers(
        pid INTEGER PRIMARY KEY, version TEXT, served_sha TEXT, served_short TEXT, dirty INTEGER,
        cmdline TEXT, launchd_label TEXT, registered_ts TEXT, venv_root TEXT, python_executable TEXT,
        pid_create_time TEXT, pid_psutil_version TEXT, {CONSUMER_ROLE_COLUMN} TEXT,
        {CONSUMER_SUPERVISION_MODE_COLUMN} TEXT, {CONSUMER_SUPERVISION_REF_COLUMN} TEXT)""")
    c.execute(f"""CREATE TABLE IF NOT EXISTS {_INTERPRETER_REGISTRATION_TABLE}(
        python_executable TEXT PRIMARY KEY, venv_root TEXT NOT NULL, code_version TEXT,
        metadata_version TEXT, catalog_verified TEXT, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, venv_device INTEGER, venv_fsid TEXT)""")
    c.execute(f"""CREATE TABLE IF NOT EXISTS {FLEET_RETIREMENT_TABLE}(
        retired_ts TEXT NOT NULL, inventory TEXT NOT NULL, identity TEXT NOT NULL,
        reason TEXT NOT NULL, evidence TEXT NOT NULL)""")
    interpreter_columns = {row[1] for row in c.execute(f"PRAGMA table_info({_INTERPRETER_REGISTRATION_TABLE})")}
    if "venv_device" not in interpreter_columns:
        c.execute(f"ALTER TABLE {_INTERPRETER_REGISTRATION_TABLE} ADD COLUMN venv_device INTEGER")
    if "venv_fsid" not in interpreter_columns:
        c.execute(f"ALTER TABLE {_INTERPRETER_REGISTRATION_TABLE} ADD COLUMN venv_fsid TEXT")
    # Existing registries predate install-refresh metadata. Keep migration additive so every consumer can continue
    # registering while a newer spendguard gradually rolls through the fleet.
    columns = {row[1] for row in c.execute("PRAGMA table_info(consumers)").fetchall()}
    for name in ("venv_root", "python_executable", "pid_create_time", "pid_psutil_version", "registered_ts"):
        if name not in columns:
            c.execute("ALTER TABLE consumers ADD COLUMN %s TEXT" % name)
    if CONSUMER_ROLE_COLUMN not in columns:
        c.execute("ALTER TABLE consumers ADD COLUMN %s TEXT" % CONSUMER_ROLE_COLUMN)
    if CONSUMER_GATE_ENFORCING_COLUMN not in columns:
        c.execute(f"ALTER TABLE consumers ADD COLUMN {CONSUMER_GATE_ENFORCING_COLUMN} INTEGER")
    for supervision_column in (CONSUMER_SUPERVISION_MODE_COLUMN, CONSUMER_SUPERVISION_REF_COLUMN):
        if supervision_column not in columns:
            c.execute("ALTER TABLE consumers ADD COLUMN %s TEXT" % supervision_column)
    migration_time = _fleet_iso()
    c.execute(
        f"INSERT OR IGNORE INTO {_INTERPRETER_REGISTRATION_TABLE}"
        "(python_executable,venv_root,code_version,metadata_version,catalog_verified,first_seen,last_seen) "
        "SELECT python_executable,venv_root,version,version,NULL,COALESCE(registered_ts,?),COALESCE(registered_ts,?) "
        "FROM consumers WHERE python_executable IS NOT NULL AND python_executable != ''",
        (migration_time, migration_time))
    c.commit()
    return c


_REGISTRATION_TEMP_ROOTS = ("/tmp", "/var/tmp", "/usr/tmp", "/private/var/folders")
_REGISTRATION_SCRATCHPAD_PARTS = (".claude", "projects")
_REGISTRATION_SCRATCHPAD_NAME = "scratchpad"
_REGISTRATION_GITDIR_PREFIX = "gitdir:"
_REGISTRATION_GIT_WORKTREES_NAME = "worktrees"


def interpreter_registration_refusal(python_executable, *, temporary_roots=None, scratchpad_root=None):
    """Classify transient interpreter paths using only their ancestors' metadata."""
    executable = pathlib.Path(python_executable).absolute()
    location = executable.parent.resolve()
    roots = temporary_roots if temporary_roots is not None else (
        *map(pathlib.Path, _REGISTRATION_TEMP_ROOTS), pathlib.Path(tempfile.gettempdir()))
    if any(location.is_relative_to(pathlib.Path(root).resolve()) for root in roots):
        return "temporary_root"
    scratch = (pathlib.Path(scratchpad_root).resolve() if scratchpad_root is not None
               else pathlib.Path.home().joinpath(*_REGISTRATION_SCRATCHPAD_PARTS).resolve())
    if location.is_relative_to(scratch):
        relative_parts = location.relative_to(scratch).parts
        if scratchpad_root is not None or _REGISTRATION_SCRATCHPAD_NAME in relative_parts:
            return "scratchpad"
    for parent in (location, *location.parents):
        git_file = parent / ".git"
        if not git_file.is_file():
            continue
        try:
            contents = git_file.read_text().strip()
        except OSError:
            continue
        if contents.startswith(_REGISTRATION_GITDIR_PREFIX):
            gitdir = pathlib.Path(contents[len(_REGISTRATION_GITDIR_PREFIX):].strip())
            if not gitdir.is_absolute():
                gitdir = parent / gitdir
            if gitdir.resolve().parent.name == _REGISTRATION_GIT_WORKTREES_NAME:
                return "linked_worktree"
    return None


def register_enforcing_interpreter(*, diagnostic_stream=None):
    """Persist THIS enforcing interpreter as a managed deployment; cheap, network-free, and fail-observable."""
    global _registration_failure
    try:
        from .. import _version, pricing
        python_executable = str(pathlib.Path(sys.executable).absolute())
        now = _fleet_iso()
        # Multiple records: preserve the first version in Python's site lookup order.
        records = _platform_accessors.installed_interpreter_distribution_records()
        metadata_version = records[0][1] if records else None
        try:
            venv_device = sqlite_file_identity(pathlib.Path(sys.prefix).stat().st_dev)
        except ValueError:
            venv_device = None
        with closing(_fleet_db()) as connection:
            with connection:
                connection.execute(
                    f"INSERT INTO {_INTERPRETER_REGISTRATION_TABLE}"
                    "(python_executable,venv_root,code_version,metadata_version,catalog_verified,first_seen,last_seen,venv_device,venv_fsid) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(python_executable) DO UPDATE SET "
                    "venv_root=excluded.venv_root,code_version=excluded.code_version,"
                    "metadata_version=excluded.metadata_version,catalog_verified=excluded.catalog_verified,"
                    "last_seen=excluded.last_seen,venv_device=excluded.venv_device,venv_fsid=excluded.venv_fsid",
                    (python_executable, str(pathlib.Path(sys.prefix).resolve()), _version.__version__,
                     metadata_version, pricing.PRICING_VERIFIED, now, now, venv_device, str(os.statvfs(sys.prefix).f_fsid)))
        _registration_failure = None
        return True
    except Exception as exc:
        _registration_failure = "%s: %s" % (type(exc).__name__, str(exc))
        if diagnostic_stream is not None:
            print(_registration_failure, file=diagnostic_stream)
        return False


def record_enforcing_interpreter_registration_failure(exception=None, captured_stderr=""):
    """Preserve an install-time registration failure for doctor without writing to the install path."""
    global _registration_failure
    failure_details = []
    if exception is not None:
        failure_details.append("%s: %s" % (type(exception).__name__, str(exception)))
    normalized_stderr = captured_stderr.strip()
    if normalized_stderr:
        failure_details.append("captured stderr: %s" % normalized_stderr)
    _registration_failure = "; ".join(failure_details) or "registration failed without diagnostic detail"


def enforcing_interpreter_registration_status():
    """Doctor-facing invariant status; a failed mandatory registration is never silently forgotten."""
    executable = str(pathlib.Path(sys.executable).resolve())
    try:
        with closing(_fleet_db(read_only=True)) as connection:
            present = connection.execute(
                f"SELECT 1 FROM {_INTERPRETER_REGISTRATION_TABLE} WHERE python_executable IN (?,?) AND venv_root=?",
                (executable, str(pathlib.Path(sys.executable).absolute()), str(pathlib.Path(sys.prefix).resolve()))).fetchone() is not None
        return {"registered": present and not _registration_failure, "error": _registration_failure, "python_executable": executable}
    except Exception as exc:
        return {"registered": False, "error": "; ".join(filter(None, (_registration_failure, str(exc)))),
                "python_executable": executable}



def _fleet_filesystem_identity(path):
    return sqlite_file_identity(path.stat().st_dev), str(os.statvfs(path).f_fsid)


def _fleet_legacy_trusted_roots():
    """Resolve the configured retirement boundary at the time of inspection."""
    defaults = [pathlib.Path.home(), pathlib.Path(tempfile.gettempdir()),
                pathlib.Path(os.path.realpath(os.path.join(os.path.abspath(os.sep), FLEET_SYSTEM_TEMP_COMPONENT)))]
    roots = config._cfg_get("fleet", "retire_legacy_trusted_roots", None)
    if roots is None:
        roots = defaults
    if not isinstance(roots, (list, tuple)):
        return []
    return [pathlib.Path(root).expanduser().resolve() for root in roots if isinstance(root, (str, os.PathLike))]


def _fleet_legacy_boundary_matches(root, ancestor, identity):
    resolved_root = root.resolve()
    resolved_ancestor = ancestor.resolve()
    for boundary in _fleet_legacy_trusted_roots():
        if not resolved_root.is_relative_to(boundary) or not resolved_ancestor.is_relative_to(boundary):
            continue
        if _fleet_filesystem_identity(boundary) != identity:
            continue
        current = resolved_ancestor
        while current != boundary:
            if os.path.ismount(current):
                break
            current = current.parent
        else:
            if not os.path.ismount(boundary):
                return True
    return False


def _fleet_interpreter_retirement_reason(entry):
    """Return the applicable retirement rule, or None when absence is unproven."""
    try:
        pathlib.Path(entry["python_executable"]).stat()
        return None
    except FileNotFoundError:
        pass
    except OSError:
        return None
    if not entry.get("venv_root"):
        return None
    root = pathlib.Path(entry["venv_root"])
    try:
        root.stat()
        return FLEET_RETIRED_EXISTING_ROOT_REASON
    except FileNotFoundError:
        pass
    except OSError:
        return None
    try:
        ancestor = root.parent
        while True:
            try:
                identity = _fleet_filesystem_identity(ancestor)
                break
            except FileNotFoundError:
                if ancestor == ancestor.parent:
                    return None
                ancestor = ancestor.parent
        device, fsid = entry.get("venv_device"), entry.get("venv_fsid")
        if device is not None or fsid is not None:
            if device is not None and fsid is not None and identity == (device, fsid):
                return FLEET_RETIRED_RECORDED_FS_REASON
            return None
        if _fleet_legacy_boundary_matches(root, ancestor, identity):
            return FLEET_RETIRED_TRUSTED_ROOT_REASON
    except (OSError, RuntimeError, ValueError, TypeError):
        return None
    return None


def _fleet_interpreter_path_is_missing(entry):
    return _fleet_interpreter_retirement_reason(entry) is not None


def _fleet_interpreter_file_absent(entry):
    """Prove the recorded interpreter file itself absent; other IO failures prove nothing."""
    try:
        pathlib.Path(entry["python_executable"]).stat()
        return False
    except FileNotFoundError:
        return True
    except OSError:
        return False


def registered_interpreters(repo_root=None, retire=False, retire_absent=False):
    """Persistent deployment inventory, optionally scoped by recorded venv path containment.

    Registrations store the venv root, not an owning repository. An external/shared venv's
    repository affinity cannot be inferred and is excluded from a repository-scoped result.
    With no scope, preserve the complete inventory independent of live process lifetime.
    ``retire`` removes records whose absence is proven by the recorded-filesystem rules;
    ``retire_absent`` additionally removes records whose interpreter file itself is proven
    absent, which is safe because a re-created environment registers itself again on its
    next gated run.
    """
    def retirement_reason(entry):
        reason = _fleet_interpreter_retirement_reason(entry)
        if reason is None and retire_absent and _fleet_interpreter_file_absent(entry):
            reason = FLEET_RETIRED_ABSENT_REREGISTRATION_REASON
        return reason

    with closing(_fleet_db(read_only=True)) as connection:
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({_INTERPRETER_REGISTRATION_TABLE})")}
        device_column = "venv_device" if "venv_device" in columns else "NULL"
        fsid_column = "venv_fsid" if "venv_fsid" in columns else "NULL"
        rows = connection.execute(
            f"SELECT python_executable,venv_root,code_version,metadata_version,catalog_verified,first_seen,last_seen,{device_column},{fsid_column} "
            f"FROM {_INTERPRETER_REGISTRATION_TABLE} ORDER BY python_executable").fetchall()
    keys = ("python_executable", "venv_root", "code_version", "metadata_version", "catalog_verified",
            "first_seen", "last_seen", "venv_device", "venv_fsid")
    inventory = [dict(zip(keys, row)) for row in rows]
    active, missing = [], []
    for entry in inventory:
        if _fleet_interpreter_path_is_missing(entry) or (retire_absent and _fleet_interpreter_file_absent(entry)):
            missing.append(entry)
        else:
            active.append(entry)
    if missing and retire:
        with closing(_fleet_db()) as connection:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                for entry in missing:
                    current = connection.execute(
                        f"SELECT {','.join(keys)} FROM {_INTERPRETER_REGISTRATION_TABLE} WHERE python_executable=? AND venv_root=?",
                        (entry["python_executable"], entry["venv_root"])).fetchone()
                    if current is None:
                        continue
                    current_entry = dict(zip(keys, current))
                    reason = retirement_reason(current_entry)
                    if current_entry != entry or not reason:
                        active.append(current_entry)
                        continue
                    _audit_fleet_retirement(connection, _INTERPRETER_REGISTRATION_TABLE,
                                            entry["python_executable"], reason, current_entry)
                    connection.execute(f"DELETE FROM {_INTERPRETER_REGISTRATION_TABLE} WHERE python_executable=? AND venv_root=?",
                                       (entry["python_executable"], entry["venv_root"]))
    inventory = active if retire else inventory
    if repo_root is None:
        return inventory
    resolved_repo_root = pathlib.Path(repo_root).expanduser().resolve()
    return [interpreter for interpreter in inventory
            if interpreter["venv_root"]
            and pathlib.Path(interpreter["venv_root"]).expanduser().resolve().is_relative_to(resolved_repo_root)]


def fleet_interpreter_environment_root(executable):
    """Infer the environment root from conventional bin paths or standalone executables."""
    parent = pathlib.Path(executable).absolute().parent
    return str((parent.parent if parent.name in ("bin", "Scripts") else parent).resolve())


def deregister_interpreter(python_executable):
    """Forget one explicitly retired deployment without changing that interpreter's gate installation."""
    requested_path = pathlib.Path(python_executable).absolute()
    resolved_executable = str(requested_path.resolve())
    requested_root = fleet_interpreter_environment_root(requested_path)
    with closing(_fleet_db()) as connection:
        with connection:
            cursor = connection.execute(
                f"DELETE FROM {_INTERPRETER_REGISTRATION_TABLE} WHERE python_executable IN (?,?) AND venv_root IN (?,?) "
                "RETURNING python_executable,venv_root",
                (str(requested_path), resolved_executable, requested_root,
                 str(requested_path.parent.parent if requested_path.parent.name in ("bin", "Scripts") else requested_path.parent)))
            deleted = [{"python_executable": executable, "venv_root": root} for executable, root in cursor.fetchall()]
            remaining = connection.execute(
                f"SELECT COUNT(*) FROM {_INTERPRETER_REGISTRATION_TABLE}").fetchone()[0]
    return {"removed": bool(deleted), "python_executable": str(requested_path), "deleted": deleted,
            "message": "Registration removed." if deleted else "No matching registration found.", "remaining": remaining}


def _cmdline(pid=None):
    """This (or another) process's command, best-effort via ps — for identifying a consumer in the fleet view. For
    SELF, sys.argv is the cheap source; ps is the cross-process fallback. Never raises."""
    if pid is None or pid == os.getpid():
        try:
            return (" ".join(sys.argv))[:400] or sys.executable
        except Exception:
            return sys.executable
    try:
        import subprocess
        return subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                              timeout=3).stdout.strip()[:400]
    except Exception:
        return ""


def _classify_fleet_pid_identity(pid, recorded_create_time, recorded_psutil_version=None):
    """Classify a registered identity without treating uncertainty as death."""
    from spendguard.manage.token_operations.owner_liveness import (
        OWNER_LIVENESS_ALIVE, OWNER_LIVENESS_DEAD, classify_recorded_owner_liveness,
    )
    try:
        process_provider = globals()["psutil"]
    except KeyError:
        import psutil as process_provider
    verdict = classify_recorded_owner_liveness(pid, recorded_create_time, recorded_psutil_version, process_provider)
    return {OWNER_LIVENESS_ALIVE: _FLEET_PID_VERIFIED_LIVE,
            OWNER_LIVENESS_DEAD: _FLEET_PID_GONE}.get(verdict, _FLEET_PID_UNVERIFIABLE)


def _resolve_current_process_supervision(supervision_mode, supervision_ref):
    """Replace an installation naming default with launchd's identity for this process.

    A caller's reference describes its intended installation, not the host's already-installed
    service. XPC_SERVICE_NAME is the identity launchd assigned to this process, including
    registrations that did not explicitly declare supervision.
    """
    if supervision_mode not in (None, SUPERVISION_LAUNCHD):
        return supervision_mode, supervision_ref, None
    managing_label = os.environ.get(LAUNCHD_SERVICE_NAME_ENV)
    if not managing_label:
        return (None, None, None) if supervision_mode == SUPERVISION_LAUNCHD else (supervision_mode, supervision_ref, None)
    if supervision_mode is None:
        try:
            result = host_scheduler.read_launchd_job_print(os.getuid(), managing_label, LAUNCHD_HEALTH_TIMEOUT_SECONDS)
            depth = 0
            verified = False
            for line in result.stdout.splitlines():
                field = line.strip()
                if depth == 1 and field == f"pid = {os.getpid()}":
                    verified = True
                if field.endswith("{"):
                    depth += 1
                elif field == "}":
                    depth -= 1
            if result.returncode or not verified:
                return None, None, None
        except (OSError, subprocess.TimeoutExpired, host_scheduler.HostSchedulerExecutionRefused):
            return None, None, None
    return SUPERVISION_LAUNCHD, managing_label, managing_label


def _update_current_consumer_declarations(role, supervision_mode, supervision_ref):
    """Upgrade this process identity's role and explicit supervision descriptor. Never raises."""
    try:
        try:
            psutil = globals()["psutil"]
        except KeyError:
            import psutil

        incoming_precedence = CONSUMER_ROLE_PRECEDENCE[role] if role is not None else None
        lower_precedence_roles = tuple(
            stored_role for stored_role, stored_precedence in CONSUMER_ROLE_PRECEDENCE.items()
            if incoming_precedence is not None and stored_precedence < incoming_precedence
        )
        if not lower_precedence_roles and supervision_mode is None:
            return
        pid = os.getpid()
        pid_create_time = repr(psutil.Process(pid).create_time())
        with closing(_fleet_db()) as connection:
            with connection:
                table_exists = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type=? AND name=?",
                    (SQLITE_TABLE_OBJECT_TYPE, CONSUMER_TABLE_NAME),
                ).fetchone()
                if table_exists and lower_precedence_roles:
                    lower_role_placeholders = ",".join("?" for _role in lower_precedence_roles)
                    connection.execute(
                        f"UPDATE {CONSUMER_TABLE_NAME} SET {CONSUMER_ROLE_COLUMN}=? "
                        f"WHERE pid=? AND pid_create_time=? AND "
                        f"({CONSUMER_ROLE_COLUMN} IS NULL OR "
                        f"{CONSUMER_ROLE_COLUMN} IN ({lower_role_placeholders}))",
                        (role, pid, pid_create_time, *lower_precedence_roles),
                    )
                if table_exists and supervision_mode is not None:
                    connection.execute(
                        f"UPDATE {CONSUMER_TABLE_NAME} SET {CONSUMER_SUPERVISION_MODE_COLUMN}=?,"
                        f"{CONSUMER_SUPERVISION_REF_COLUMN}=?,launchd_label=? "
                        f"WHERE pid=? AND pid_create_time=?",
                        (supervision_mode, supervision_ref, supervision_ref, pid, pid_create_time),
                    )
    except Exception:
        pass


def register_consumer(label=None, role=None, supervision_mode=None, supervision_ref=None):
    """Record THIS process in the fleet registry — idempotent (once per process), cheap, NEVER raises. Called on the
    first LLM call (adapters.call) and from daemon entrypoints (mcp_server/serve/drain), so every process that could be
    running stale code against a provider is tracked. Stores the EXACT served commit (release.served_sha) + the loaded
    __version__, so staleness is read off the real loaded code, not a start-time guess. Supervision is caller-declared;
    no command-line or process inspection is used to infer it. ``label`` remains a legacy storage alias only."""
    global _consumer_deregister_hook_pid, _registered_pid
    if supervision_mode not in (None, SUPERVISION_LAUNCHD):
        return
    try:
        served_identity = (platform_accessors.resolve_served_sha() or {}) if _registered_pid != os.getpid() else {}
    except Exception:
        return
    _consumer_registration_lock.acquire()
    try:
        current_pid = os.getpid()
        if supervision_mode not in (None, SUPERVISION_LAUNCHD):
            return
        supervision_mode, supervision_ref, discovered_launchd_label = _resolve_current_process_supervision(
            supervision_mode, supervision_ref)
        if _registered_pid == current_pid:
            if role is not None or supervision_mode is not None:
                _update_current_consumer_declarations(role, supervision_mode, supervision_ref)
            return
        resolved_role = CONSUMER_ROLE_UNSPECIFIED if role is None else role
        try:
            from .. import _version
            import spendguard.manage.admission.admission_accessors as gate
            # Observe THIS process without require()/install(): those would repair
            # the state being attested. Legacy registrations have no proof.
            try:
                consumer_gate_enforcing = not gate.resolve__disabled() and gate.resolve__enforcement_armed()
            except Exception:
                consumer_gate_enforcing = False
            s = served_identity
            now = _fleet_iso()
            try:
                try:
                    psutil = globals()["psutil"]
                except KeyError:
                    import psutil

                pid_create_time = repr(psutil.Process(current_pid).create_time())
                pid_psutil_version = psutil.__version__
            except Exception:
                pid_create_time = None
                pid_psutil_version = None
            with closing(_fleet_db()) as c:
                with c:
                    c.execute("INSERT OR REPLACE INTO consumers "
                              "(pid,version,served_sha,served_short,dirty,cmdline,launchd_label,registered_ts,"
                              f"venv_root,python_executable,pid_create_time,pid_psutil_version,{CONSUMER_ROLE_COLUMN},"
                              f"{CONSUMER_SUPERVISION_MODE_COLUMN},{CONSUMER_SUPERVISION_REF_COLUMN},"
                              f"{CONSUMER_GATE_ENFORCING_COLUMN}) "
                              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (current_pid, getattr(_version, "__version__", None), s.get("sha"), s.get("short"),
                               1 if s.get("dirty") else 0, _cmdline(), discovered_launchd_label or label, now,
                               sys.prefix, sys.executable,
                               pid_create_time, pid_psutil_version, resolved_role, supervision_mode, supervision_ref,
                               int(consumer_gate_enforcing)))
            if _consumer_deregister_hook_pid != current_pid:
                atexit.register(_deregister_consumer_at_exit, current_pid, pid_create_time)
                _consumer_deregister_hook_pid = current_pid
            _registered_pid = current_pid
        except Exception:
            pass
    finally:
        _consumer_registration_lock.release()


def deregister_consumer(pid, pid_create_time):
    """Remove exactly one consumer identity; shutdown-time registry failures never escape."""
    try:
        with closing(_fleet_db()) as connection:
            with connection:
                table_exists = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type=? AND name=?",
                    (SQLITE_TABLE_OBJECT_TYPE, CONSUMER_TABLE_NAME),
                ).fetchone()
                if table_exists:
                    connection.execute(
                        "DELETE FROM consumers WHERE pid=? AND pid_create_time IS ?",
                        (pid, pid_create_time),
                    )
    except Exception:
        pass


def _deregister_consumer_at_exit(registered_pid, pid_create_time):
    """Deregister only in the process that installed this hook, never in an inherited fork."""
    if os.getpid() == registered_pid:
        deregister_consumer(registered_pid, pid_create_time)


def _fleet_iso():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _audit_fleet_retirement(connection, inventory, identity, reason, evidence):
    """Record full evidence in the same transaction that retires an identity."""
    connection.execute(f"INSERT INTO {FLEET_RETIREMENT_TABLE} VALUES(?,?,?,?,?)",
                       (_fleet_iso(), inventory, str(identity), reason, json.dumps(evidence)))


def fleet_retired_identity_count(inventory):
    """Count durable retirements, including zero for registries predating the audit schema."""
    with closing(_fleet_db(read_only=True)) as connection:
        exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type=? AND name=?",
                                    (SQLITE_TABLE_OBJECT_TYPE, FLEET_RETIREMENT_TABLE)).fetchone()
        if not exists:
            return 0
        return connection.execute(f"SELECT COUNT(*) FROM {FLEET_RETIREMENT_TABLE} WHERE inventory=?",
                                  (inventory,)).fetchone()[0]


def running_consumers(prune=False, include_gone=False):
    """The live fleet: one dict per registered process that is still alive, each with `stale` (its served_sha differs
    from the current green pointer — it is running code older/other than what deploy promoted). Dead pids are pruned
    from the registry only when explicitly requested. `stale` is None when it cannot be told (no green pointer, or a consumer with no
    served_sha — a pinned, non-git install — in which case `version` is the only signal). $0, never raises."""
    g = platform_accessors.resolve_green_pointer() or {}
    green_sha = g.get("sha")
    out, gone = [], []
    inventory_surface = "consumer registry"
    try:
        with closing(_fleet_db(read_only=not prune)) as c:
            consumer_columns = {column[1] for column in c.execute("PRAGMA table_info(consumers)")}
            enforcement_expression = (CONSUMER_GATE_ENFORCING_COLUMN
                                      if CONSUMER_GATE_ENFORCING_COLUMN in consumer_columns else "NULL")
            version_expression = "pid_psutil_version" if "pid_psutil_version" in consumer_columns else "NULL"
            rows = c.execute(
                "SELECT pid,version,served_sha,served_short,dirty,cmdline,launchd_label,registered_ts,"
                f"pid_create_time,{version_expression},{CONSUMER_ROLE_COLUMN},{CONSUMER_SUPERVISION_MODE_COLUMN},"
                f"{CONSUMER_SUPERVISION_REF_COLUMN},python_executable,{enforcement_expression} FROM consumers"
            ).fetchall()
            for inventory_row in rows:
                inventory_surface = f"consumer row:{inventory_row!r}"
                (pid, ver, sha, short, dirty, cmd, label, reg, recorded_create_time, recorded_psutil_version, role,
                 supervision_mode, supervision_ref, python_executable, recorded_enforcement) = inventory_row
                inventory_surface = f"consumer pid:{pid}"
                identity_state = _classify_fleet_pid_identity(pid, recorded_create_time, recorded_psutil_version)
                if identity_state == _FLEET_PID_GONE:
                    gone.append((pid, recorded_create_time, inventory_row))
                    if not include_gone:
                        continue
                identity_verified = identity_state == _FLEET_PID_VERIFIED_LIVE
                pin = None
                pin_error = None
                if python_executable:
                    from .setup import expected_venv_version, read_venv_version_pin
                    from ._version import __version__
                    try:
                        venv = pathlib.Path(python_executable).parent.parent
                        expected = expected_venv_version(venv, __version__)
                        pin = read_venv_version_pin(venv)
                    except (OSError, ValueError) as exc:
                        pin_error = str(exc)
                if not identity_verified:
                    stale = None
                elif pin_error:
                    stale = True
                elif pin is not None:
                    installed = pinned_consumer_installed_version(python_executable)
                    stale = ver != expected or installed != expected
                    if stale:
                        pin_error = (f"pinned version {expected}, installed version {installed}, "
                                     f"running version {ver or 'missing'}")
                elif python_executable and ver != expected:
                    stale = True
                elif not green_sha or not sha:
                    stale = None
                else:
                    stale = (sha != green_sha)
                declared_supervised = supervision_mode == SUPERVISION_LAUNCHD and bool(supervision_ref)
                classification = "stale" if stale and declared_supervised else (
                    "supervised" if declared_supervised else "unsupervised")
                out.append({"pid": pid, "version": ver, "served_sha": sha, "served_short": short,
                            "dirty": bool(dirty), "cmdline": cmd, "launchd_label": label, "registered_ts": reg,
                            "pid_create_time": recorded_create_time, "pid_psutil_version": recorded_psutil_version, "identity_verified": identity_verified,
                            "liveness": identity_state,
                            "role": role or CONSUMER_ROLE_DAEMON, "stale": stale,
                            "supervision_mode": supervision_mode, "supervision_ref": supervision_ref,
                            "supervised": declared_supervised, "classification": classification,
                            "python_executable": python_executable,
                            "gate_enforcing": (None if recorded_enforcement is None else recorded_enforcement == 1),
                            "pinned_version": pin, "pin_error": pin_error})
            if prune and gone:
                with c:
                    c.execute("BEGIN IMMEDIATE")
                    for pid, create_time, evidence in gone:
                        current = c.execute("SELECT pid_create_time,pid_psutil_version FROM consumers WHERE pid=?",
                                            (pid,)).fetchone()
                        if (current is None or current != (create_time, evidence[FLEET_CONSUMER_PSUTIL_VERSION_INDEX]) or
                                _classify_fleet_pid_identity(pid, *current) != _FLEET_PID_GONE):
                            continue
                        _audit_fleet_retirement(c, CONSUMER_TABLE_NAME, pid, FLEET_RETIRED_GONE_REASON, evidence)
                        c.execute("DELETE FROM consumers WHERE pid=? AND pid_create_time IS ?", (pid, create_time))
    except Exception as exc:
        out.append({"pid": 0, "liveness": _FLEET_PID_UNVERIFIABLE, "identity_verified": False,
                    "stale": None, "classification": "UNREVIEWED", "role": CONSUMER_ROLE_DAEMON,
                    "python_executable": None, "supervision_mode": None, "supervision_ref": None,
                    "inventory_surface": inventory_surface,
                    "error": f"{inventory_surface} enumeration failed: {exc}"})
    return out


def fleet_control_restarts_enabled():
    """Return the env-first configured mutation kill switch."""
    raw = os.getenv(FLEET_RESTARTS_ENABLED_ENV)
    if raw is None:
        raw = config._cfg_get("fleet", "restarts_enabled", FLEET_RESTARTS_ENABLED_DEFAULT)
    return raw if isinstance(raw, bool) else str(raw).strip().lower() not in ("0", "false", "no", "off")


def fleet_restart_confirm_timeout_s():
    """Return the declared bounded wait for observing a requested restart's outcome."""
    return float(config._cfg_get("fleet", "restart_confirm_timeout_s", FLEET_RESTART_CONFIRM_TIMEOUT_DEFAULT_S))


def fleet_registration_predates_restart(registration, pre_restart_inventory):
    """Return whether this registration is a process already registered before the restart request.

    A process is its pid plus its create time: a reused pid with another create time is a new
    process. With either create time missing the two cannot be told apart, so they count as the
    same process and the registration proves nothing about the restart."""
    created = registration.get("pid_create_time")
    return any(registration.get("pid") == process["pid"]
               and (created is None or process.get("pid_create_time") is None
                    or created == process["pid_create_time"])
               for process in pre_restart_inventory)


def fleet_registration_on_target(registration, green_sha, target_version):
    """Return whether a registration's own frozen identity is the rollout target.

    An editable install registers the commit it imported, and that commit alone decides. A wheel
    install registers no commit by design (``release.served_sha``), so its version decides."""
    served_sha = registration.get("served_sha")
    if served_sha is None:
        return bool(target_version) and registration.get("version") == target_version
    return bool(green_sha) and served_sha == green_sha


def confirm_fleet_restarts(requested, green_sha, target_version, pre_restart_inventory, *,
                           clock=time.monotonic, sleep=time.sleep):
    """Observe every requested supervised restart within ONE declared wait shared by all of them.

    Only launchd-supervised rows can confirm: a process that did not exist before the request
    registers under the same label, proven live, with an identity on the target. This observes
    that the restart happened; the caller still proves the installation behind the registration.
    Rows still pending when the declared wait expires are reported by the caller as not observed
    converged; uncertainty never confirms."""
    pending = {entry["launchd_label"] for entry in requested if entry.get("launchd_label")}
    confirmed = []
    deadline = clock() + max(0.0, fleet_restart_confirm_timeout_s())
    while pending and clock() < deadline:
        for row in running_consumers(prune=False):
            if row.get("classification") == "UNREVIEWED":
                continue
            label = row.get("supervision_ref") if row.get("supervision_mode") == SUPERVISION_LAUNCHD else None
            if (label in pending and row.get("identity_verified")
                    and row.get("liveness") == _FLEET_PID_VERIFIED_LIVE
                    and not fleet_registration_predates_restart(row, pre_restart_inventory)
                    and fleet_registration_on_target(row, green_sha, target_version)):
                confirmed.append({"pid": row["pid"], "launchd_label": label,
                                  "target_sha": green_sha, "target_version": target_version,
                                  "registration": row})
                pending.discard(label)
        if pending:
            sleep(min(FLEET_RESTART_CONFIRM_POLL_INTERVAL_S, max(0.0, deadline - clock())))
    return confirmed


def fleet_restart_outcome_for_consumer(outcome, consumer):
    """Narrow one ``restart_stale`` result to the entries about one pre-restart registration.

    Entries that name no process (an inventory gap that refused the whole request) concern every
    consumer and are kept; a confirmation names the successor, so it is matched by label."""
    def concerns_consumer(key, entry):
        if key == FLEET_RESTART_CONFIRMED_KEY:
            return entry.get("launchd_label") == consumer.get("supervision_ref")
        return entry.get("pid") in (None, consumer["pid"])

    return {key: [entry for entry in value if concerns_consumer(key, entry)] if isinstance(value, list) else value
            for key, value in outcome.items()}


def kickstart_declared_launchd_consumer(label):
    """Kickstart one declared launchd label through the package's shared launchctl helper."""
    from ..manage.token_operations import token_operations_accessors
    result = token_operations_accessors.resolve_run_declared_launchd_action(("kickstart", "-k"), label)
    return {"ok": result.returncode == 0, "detail": result.stderr.strip() or result.stdout.strip()}


def bootout_declared_launchd_consumer(label):
    """Boot out one declared launchd label through the package's shared launchctl helper."""
    from ..manage.token_operations import token_operations_accessors
    result = token_operations_accessors.resolve_run_declared_launchd_action(("bootout",), label)
    return {"ok": result.returncode == 0, "detail": result.stderr.strip() or result.stdout.strip()}


def launchd_consumer_label_loaded(label):
    """Return whether launchd currently owns ``label``; uncertainty is represented by ``None``."""
    if not label:
        return False
    try:
        from ..manage.token_operations import token_operations_accessors
        result = token_operations_accessors.resolve_run_declared_launchd_action(("print",), label)
    except Exception:
        return None
    return result.returncode == 0


def fleet_restart_inventory_failures(inventory):
    """Name every inventory gap that prohibits restarting any consumer."""
    return [{"why": row.get("error"), "inventory_surface": row.get("inventory_surface")}
            for row in inventory if row.get("classification") == "UNREVIEWED"]


def restart_stale(apply=False, consumer_id=None, all_supervised=False, confirm=False, target_version=None):
    """Bring the fleet onto the green commit. For each STALE live consumer, resolve its launchd label; a
    launchd-MANAGED one is kickstarted (`launchctl kickstart -k` → it respawns onto the latest code). An unsupervised
    stale process is NEVER killed (we could not bring it back) — daemons are returned in `warn` for the operator to
    restart, while ephemeral one-shots are returned in `transient` because they will exit on their own. `apply=False`
    (default) is a DRY RUN: it reports what it WOULD do without touching anything. `consumer_id` selects one
    consumer pid, or several when given a collection. With `confirm=True` every restart is requested first and all of
    them are then observed within ONE declared `fleet.restart_confirm_timeout_s` wait; each label whose new process
    registers on the target is appended to `confirmed` with that registration. The target is the green commit, or
    `target_version` for a wheel install, which registers no commit. Returns
    {restarted:[...], confirmed:[...], warn:[...], transient:[...], dry_run:bool}. $0, never raises — a restart
    hiccup is reported, not thrown."""
    restarted, requested, confirmed, failed, warn, transient = [], [], [], [], [], []
    green_sha = None
    try:
        green_sha = (platform_accessors.resolve_green_pointer() or {}).get("sha")
    except Exception:
        pass
    enabled = fleet_control_restarts_enabled()
    inventory = running_consumers(prune=apply)
    failed.extend(fleet_restart_inventory_failures(inventory))
    if failed:
        return {"restarted": restarted, FLEET_RESTART_CONFIRMED_KEY: confirmed,
                FLEET_RESTART_REQUESTED_KEY: requested, FLEET_RESTART_FAILURE_KEY: failed,
                "warn": warn, FLEET_RESTART_TRANSIENT_KEY: transient, "dry_run": not apply,
                "disabled": apply and not enabled}
    selected_ids = (None if consumer_id is None else {str(consumer_id)} if isinstance(consumer_id, (str, int))
                    else {str(selected) for selected in consumer_id})
    # One kickstart restarts everything launchd runs under a label: asking again for a second
    # registration of that label would kill the process the first request just started.
    label_actions = {}
    for c in inventory:
        if selected_ids is not None and str(c["pid"]) not in selected_ids:
            continue
        if not c.get("identity_verified"):
            warn.append({"pid": c["pid"], "cmdline": c["cmdline"],
                         "why": "stale but pid identity could not be verified — not kickstarting"})
            continue
        if not all_supervised and selected_ids is None and not c.get("stale"):
            if c.get("stale") is None:
                warn.append({"pid": c["pid"], "cmdline": c["cmdline"], "why": "version unknown vs green (pinned install?)"})
            continue
        label = c.get("supervision_ref") if c.get("supervision_mode") == SUPERVISION_LAUNCHD else None
        if not label:
            if c.get("role") == CONSUMER_ROLE_EPHEMERAL:
                transient.append({"pid": c["pid"], "cmdline": c["cmdline"],
                                  "why": FLEET_RESTART_TRANSIENT_EPHEMERAL_REASON})
            else:
                warn.append({"pid": c["pid"], "cmdline": c["cmdline"],
                             "why": "cannot restart — not supervised; restart it manually"})
            continue
        if not green_sha:
            warn.append({"pid": c["pid"], "cmdline": c["cmdline"],
                         "why": "cannot restart — no promoted green pointer"})
            continue
        label_loaded = launchd_consumer_label_loaded(label)
        if label_loaded is not True:
            warn.append({"pid": c["pid"], "cmdline": c["cmdline"],
                         "why": ("cannot restart — recorded launchd label is not currently loaded"
                                 if label_loaded is False else
                                 "cannot restart — launchd label state could not be verified")})
            continue
        if not apply:
            restarted.append({"pid": c["pid"], "launchd_label": label, "action": "would kickstart"})
            continue
        if not enabled:
            warn.append({"pid": c["pid"], "cmdline": c["cmdline"],
                         "why": "control-plane restarts disabled by kill switch"})
            continue
        if label not in label_actions:
            try:
                label_actions[label] = kickstart_declared_launchd_consumer(label)
            except Exception as exc:
                label_actions[label] = {"ok": False, "detail": "%s: %s" % (type(exc).__name__, exc)}
        action = label_actions[label]
        restarted.append({"pid": c["pid"], "launchd_label": label,
                          "action": "kickstarted" if action.get("ok") else "kickstart FAILED",
                          "detail": action.get("detail")})
        if not action.get("ok"):
            failed.append({"pid": c["pid"], "launchd_label": label,
                           "why": "kickstart failed", "detail": action.get("detail")})
        else:
            requested.append({"pid": c["pid"], "launchd_label": label, "target_sha": green_sha})
    if apply and confirm and requested:
        confirmed.extend(confirm_fleet_restarts(requested, green_sha, target_version, inventory))
    return {"restarted": restarted, FLEET_RESTART_CONFIRMED_KEY: confirmed,
            FLEET_RESTART_REQUESTED_KEY: requested,
            FLEET_RESTART_FAILURE_KEY: failed, "warn": warn,
            FLEET_RESTART_TRANSIENT_KEY: transient, "dry_run": not apply, "disabled": apply and not enabled}


def stop_supervised_consumer(consumer_id, apply=False):
    """Plan or boot out one identity-verified, explicitly launchd-supervised consumer."""
    inventory = running_consumers(prune=False)
    gap = next((row for row in inventory if row.get("classification") == "UNREVIEWED"), None)
    if gap:
        return {"ok": False, "consumer": consumer_id, "why": gap.get("error"),
                "inventory_surface": gap.get("inventory_surface")}
    consumer = next((row for row in inventory if str(row["pid"]) == str(consumer_id)), None)
    if consumer is None or not consumer.get("identity_verified"):
        return {"ok": False, "consumer": consumer_id, "why": "consumer identity is absent or not verified"}
    if not consumer.get("supervised"):
        return {"ok": False, "consumer": consumer_id, "why": "cannot stop — not supervised"}
    if not apply:
        return {"ok": True, "consumer": consumer_id, "action": "would bootout",
                "launchd_label": consumer["supervision_ref"], "dry_run": True}
    try:
        result = bootout_declared_launchd_consumer(consumer["supervision_ref"])
    except Exception as exc:
        result = {"ok": False, "detail": "%s: %s" % (type(exc).__name__, exc)}
    return {"ok": bool(result.get("ok")), "consumer": consumer_id,
            "action": "booted out" if result.get("ok") else "bootout FAILED",
            "launchd_label": consumer["supervision_ref"], "detail": result.get("detail"), "dry_run": False}


_INSTALL_FINGERPRINT_MARKER = ".spendguard_dep_fingerprint"
_CONSUMER_INSTALL_PROBE_TIMEOUT_S = 15
_CONSUMER_EDITABLE_REFRESH_TIMEOUT_S = 180
_CONSUMER_INSTALL_PROBE = (
    "import importlib.metadata as m,json,pathlib,site,spendguard;from spendguard import pricing;"
    "d=None;"
    "exec(\"try:\\n d=m.distribution('llm-spendguard')\\n"
    "except (m.PackageNotFoundError,StopIteration):\\n pass\");"
    "u=d.read_text('direct_url.json') if d else None;"
    "a=[];r=set();s={pathlib.Path(p).resolve() for p in site.getsitepackages()};"
    "exec(\"if d:\\n for x in m.distributions():\\n  n=(x.metadata.get('Name') or '').lower().replace('_','-')\\n"
    "  if n=='llm-spendguard':\\n   p=pathlib.Path(x._path).resolve()\\n   if p.suffix=='.dist-info' and p.parent in s and x.read_text('RECORD'): r.add(str(p))\\n   q=x.read_text('direct_url.json')\\n"
    "   if q and json.loads(q).get('dir_info',{}).get('editable'): a.append(str(x._path))\");"
    "print(json.dumps({'code_version':spendguard.__version__,'metadata_version':d.version if d else None,"
    "'module_path':str(pathlib.Path(spendguard.__file__).resolve()),"
    "'selected_metadata_path':str(d._path) if d else None,'editable_metadata_paths':a,'install_records':sorted(r),"
    "'catalog_verified':pricing.PRICING_VERIFIED,"
    "'editable':bool(u and json.loads(u).get('dir_info',{}).get('editable')),"
    "'distribution_present':d is not None}))"
)


def _dependency_fingerprint(pyproject_path=None):
    """Stable hash of the declared dependency set (base + named optional groups). Pure TOML parsing: ordering and
    formatting do not affect it, while adding/removing/moving a requirement does."""
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
    path = pathlib.Path(pyproject_path) if pyproject_path else pathlib.Path(__file__).resolve().parents[3] / "pyproject.toml"
    with path.open("rb") as fh:
        project = tomllib.load(fh).get("project") or {}
    normalized = ["project:" + "".join(str(dep).split()) for dep in project.get("dependencies", [])]
    for group, dependencies in (project.get("optional-dependencies") or {}).items():
        normalized.extend("optional:%s:%s" % (group, "".join(str(dep).split())) for dep in dependencies)
    return hashlib.sha256("\n".join(sorted(normalized)).encode("utf-8")).hexdigest()


DISTRIBUTION_VERSION_SYMBOL = "__version__"


def distribution_declared_module_versions(source, filename):
    """Parse literal version assignments without executing checkout code."""
    try:
        assignments = ast.parse(source, filename=str(filename)).body
    except SyntaxError as exc:
        raise ValueError(f"cannot parse deployed module {str(filename)!r}") from exc
    versions = []
    for node in assignments:
        if not isinstance(node, ast.Assign) or not any(
                isinstance(name, ast.Name) and name.id == DISTRIBUTION_VERSION_SYMBOL for name in node.targets):
            continue
        try:
            versions.append(ast.literal_eval(node.value))
        except (ValueError, TypeError) as exc:
            raise ValueError("deployed version is not uniquely established") from exc
    return versions


def _refresh_editable_install(python_executable, repo_root, timeout=_CONSUMER_EDITABLE_REFRESH_TIMEOUT_S, *, wheel_cache=None):
    """Compatibility boundary for tests; installation behavior lives in setup.install-hook machinery."""
    from .setup import refresh_consumer_editable_package
    import tomllib
    from .offline_python_build import PYTHON_BUILD_PROJECT_FILENAME
    project = tomllib.loads((pathlib.Path(repo_root) / PYTHON_BUILD_PROJECT_FILENAME).read_text())
    setuptools_config = project["tool"]["setuptools"]
    attribute = setuptools_config["dynamic"]["version"]["attr"].split(".")
    if attribute[-1] != DISTRIBUTION_VERSION_SYMBOL:
        raise ValueError("checkout version attribute is unsupported")
    roots = setuptools_config["packages"]["find"]["where"]
    modules = [pathlib.Path(repo_root, root, *attribute[:-1]).with_suffix(".py") for root in roots]
    modules = [module for module in modules if module.is_file()]
    if len(modules) != 1:
        raise ValueError("checkout version module is not uniquely established")
    versions = distribution_declared_module_versions(modules[0].read_text(), modules[0])
    if len(versions) != 1 or not isinstance(versions[0], str) or not versions[0]:
        raise ValueError(f"checkout version is not uniquely established: {modules[0]}")
    options = {"expected_version": versions[0]}
    if wheel_cache is not None:
        options["wheel_cache"] = wheel_cache
    refresh_consumer_editable_package(python_executable, repo_root, timeout, **options)


def _consumer_install_state(python_executable, repo_root, source_version,
                            timeout=_CONSUMER_INSTALL_PROBE_TIMEOUT_S):
    """Resolve one interpreter's package provenance without importing it into this process."""
    with platform_accessors.resolve_distribution_probe_environment(timeout) as environment:
        result = subprocess.run([str(python_executable), "-c", _CONSUMER_INSTALL_PROBE],
                                capture_output=True, text=True, timeout=timeout, env=environment)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "install probe failed").strip())
    details = json.loads(result.stdout)
    module_path = pathlib.Path(details["module_path"]).resolve()
    source_root = (repo_root / "src").resolve()
    if not details.get("distribution_present", True):
        details["state"] = (
            "pathinjected_managed" if module_path.is_relative_to(source_root)
            else "pathinjected_foreign"
        )
        return details
    shadowed_editable = (not details["editable"] and module_path.is_relative_to(source_root)
                         and bool(details.get("editable_metadata_paths")))
    details["state"] = (
        "editable_duplicate_records" if len(details.get("install_records", [])) > 1
        else "editable_current" if details["editable"] and module_path.is_relative_to(source_root)
        and details["code_version"] == source_version and details["metadata_version"] == source_version
        else "editable_shadowed_by_egg_info" if shadowed_editable
        else "editable_stale" if details["editable"] else "noneditable_pinned"
    )
    return details


def _consumer_install_is_verified_fresh(install_state, source_version, catalog_version):
    """Freshness is package identity, except that known editable-shadowing is always an invalid deployment."""
    if install_state.get("state") == "pathinjected_managed":
        return (
            install_state.get("code_version") == source_version
            and install_state.get("catalog_verified") == catalog_version
        )
    return (
        install_state.get("state") not in ("editable_shadowed_by_egg_info", "editable_duplicate_records")
        and install_state.get("code_version") == source_version
        and install_state.get("metadata_version") == source_version
        and install_state.get("catalog_verified") == catalog_version
    )


def consumer_install_drift(include_pinned=False):
    """Return actionable install skew for registered consumer venvs; read-only and idempotent."""
    from spendguard.platform._version import __version__
    from spendguard.platform.manifest import MANIFEST_DISTRIBUTION_NAME
    from .. import pricing
    repo_root = pathlib.Path(__file__).resolve().parents[3]
    checkout_available = (repo_root / "pyproject.toml").is_file()
    drift = []
    try:
        with closing(_fleet_db(read_only=True)) as connection:
            consumers = connection.execute(
                "SELECT DISTINCT venv_root,python_executable FROM consumers WHERE venv_root IS NOT NULL "
                "AND venv_root != '' ORDER BY venv_root").fetchall()
    except Exception:
        return []
    for venv, registered_python in consumers:
        python_executable = pathlib.Path(registered_python) if registered_python else pathlib.Path(venv) / "bin" / "python"
        try:
            from .setup import expected_venv_version, read_venv_version_pin
            expected = expected_venv_version(venv, __version__)
            pin = read_venv_version_pin(venv)
        except Exception as exc:
            drift.append({"venv": venv, "error": str(exc)})
            continue
        try:
            details = _consumer_install_state(python_executable, repo_root, expected)
            if (pin is not None and include_pinned and _consumer_install_is_verified_fresh(
                    details, expected, details.get("catalog_verified"))):
                drift.append({"venv": venv, **details, "pinned_version": pin, "pin_converged": True})
                continue
            if not _consumer_install_is_verified_fresh(
                    details, expected, details.get("catalog_verified") if pin is not None else pricing.PRICING_VERIFIED):
                if pin is not None:
                    drift.append({"venv": venv, **details, "pinned_version": pin,
                                  "error": f"pinned version {pin}, installed version {details.get('metadata_version') or 'missing'}"})
                    continue
                if details["state"] == "editable_shadowed_by_egg_info":
                    remediation = "remove stale in-tree metadata: %s" % details.get("selected_metadata_path")
                elif details["state"] == "noneditable_pinned" or not checkout_available:
                    remediation = f"{python_executable} -m pip install --upgrade {MANIFEST_DISTRIBUTION_NAME}"
                else:
                    remediation = f"{python_executable} -m pip install -e {repo_root}"
                drift.append({"venv": venv, **details,
                              "remediation": remediation})
        except Exception as exc:
            remediation = (f"{python_executable} -m pip install -e {repo_root}" if checkout_available
                           else f"{python_executable} -m pip install --upgrade {MANIFEST_DISTRIBUTION_NAME}")
            drift.append({"venv": venv, "error": str(exc), **({"remediation": remediation} if pin is None else {})})
    return drift


def pinned_consumer_installed_version(python_executable):
    """Read distribution metadata in the consumer interpreter, independently of its running version."""
    from .manifest import MANIFEST_DISTRIBUTION_NAME
    environment = os.environ.copy()
    environment["GATE_DISABLE"] = "1"
    probe = "import importlib.metadata,sys; print(importlib.metadata.version(sys.argv[1]))"
    try:
        result = subprocess.run([str(python_executable), "-I", "-c", probe, MANIFEST_DISTRIBUTION_NAME],
                                capture_output=True, text=True, timeout=_CONSUMER_INSTALL_PROBE_TIMEOUT_S,
                                env=environment, check=True)
    except (OSError, subprocess.SubprocessError):
        return "missing or unreadable"
    return result.stdout.strip() or "missing or unreadable"


def refresh_stale_installs(apply=False):
    """Refresh editable install metadata for each distinct registered consumer venv whose dependency marker differs
    from this checkout. Dry-run only classifies. Failures are isolated per venv and returned, never raised."""
    refreshed, skipped_current, failed, skipped_pinned = [], [], [], []
    consumers = []
    try:
        with closing(_fleet_db()) as c:
            consumers = c.execute(
                "SELECT venv_root,python_executable FROM consumers WHERE venv_root IS NOT NULL "
                "AND venv_root != '' ORDER BY venv_root"
            ).fetchall()
    except Exception:
        return {"refreshed": [], "skipped_current": [],
                "failed": [{"venv": None, "error": "could not read fleet registry"}], "no_consumers": True}

    distinct = {}
    for venv_root, python_executable in consumers:
        distinct.setdefault(str(pathlib.Path(venv_root)), python_executable)
    if not distinct:
        return {"refreshed": [], "skipped_current": [], "failed": [], "no_consumers": True}

    from spendguard.platform._version import __version__
    repo_root = pathlib.Path(__file__).resolve().parents[3]
    try:
        current = _dependency_fingerprint(repo_root / "pyproject.toml")
    except Exception as exc:
        return {"refreshed": [], "skipped_current": [],
                "failed": [{"venv": v, "error": "dependency fingerprint: %s" % str(exc)[:300]}
                           for v in distinct], "no_consumers": False}

    for venv, registered_python in distinct.items():
        from .setup import read_venv_version_pin
        try:
            pin = read_venv_version_pin(venv)
        except (OSError, ValueError) as exc:
            failed.append({"venv": venv, "error": str(exc)})
            continue
        if pin is not None:
            skipped_pinned.append({"venv": venv, "pinned_version": pin})
            continue
        marker = pathlib.Path(venv) / _INSTALL_FINGERPRINT_MARKER
        python_executable = pathlib.Path(registered_python) if registered_python else pathlib.Path(venv) / "bin" / "python"
        try:
            install_state = _consumer_install_state(python_executable, repo_root, __version__)
            marker_current = marker.read_text().strip() == current
            if install_state["state"] == "editable_current" and marker_current:
                skipped_current.append(venv)
                continue
        except (OSError, UnicodeError, RuntimeError, ValueError, KeyError, json.JSONDecodeError):
            pass
        if not apply:
            refreshed.append(venv)                    # would refresh; result shape stays identical for dry-run
            continue
        try:
            _refresh_editable_install(python_executable, repo_root)
            marker.write_text(current + "\n")
            refreshed.append(venv)
        except Exception as exc:
            failed.append({"venv": venv, "error": str(exc)[:500]})
    return {"refreshed": refreshed, "skipped_current": skipped_current,
            "failed": failed, "skipped_pinned": skipped_pinned, "no_consumers": False}


def reconcile_registered_host_installations(discovered=None):
    """Reconcile mechanically discovered spendguard installations against the authoritative registry."""
    discovery = discover_host_spendguard_installations() if discovered is None else discovered
    if isinstance(discovery, dict):
        installations = discovery["installations"]
        gaps = list(discovery["gaps"])
    else:
        installations = discovery
        gaps = []
    registered = {(str(pathlib.Path(row["python_executable"]).resolve()),
                   str(pathlib.Path(row["venv_root"]).resolve())) for row in registered_interpreters()}
    escapes = []
    for installation in installations:
        executable_path = pathlib.Path(installation["python_executable"]).absolute()
        executable = str(executable_path.resolve())
        identity = (executable, fleet_interpreter_environment_root(executable_path))
        if identity in registered:
            continue
        unresolved_executable = str(executable_path)
        escapes.append({**installation, "python_executable": unresolved_executable,
                        "remediation": f"spendguard install-hook --user --python {unresolved_executable}"})
    return {"complete": not escapes and not gaps, "discovered": installations,
            "escapes": escapes, "gaps": gaps}


def fleet_missing_pipx_inventory_gap():
    """Prove all applicable pipx venv directories empty, or return a named gap."""
    # pipx paths.py: explicit PIPX_HOME overrides platformdirs and historical homes;
    # inspect both historical and current defaults when no override is set.
    # https://github.com/pypa/pipx/blob/main/src/pipx/paths.py
    override = os.environ.get(FLEET_PIPX_HOME_ENV)
    if override:
        homes = [pathlib.Path(override).expanduser()]
    else:
        try:
            from platformdirs import user_data_path
        except ImportError as exc:
            return {"source": FLEET_PIPX_INVENTORY_SOURCE,
                    "reason": f"pipx executable missing; cannot resolve platform home: {exc}"}
        home = pathlib.Path.home()
        homes = [user_data_path(FLEET_PIPX_INVENTORY_SOURCE), home / ".local" / "pipx"]
        if os.name == "nt":
            homes.append(home / "pipx")
    for home in homes:
        venvs = home / "venvs"
        try:
            with os.scandir(venvs) as entries:
                if next(entries, None) is not None:
                    return {"source": FLEET_PIPX_INVENTORY_SOURCE,
                            "reason": f"pipx executable missing; venvs exist in {venvs}"}
        except FileNotFoundError as exc:
            if not os.path.lexists(venvs):
                continue
            return {"source": FLEET_PIPX_INVENTORY_SOURCE,
                    "reason": f"pipx executable missing; cannot inventory {venvs}: {exc}"}
        except OSError as exc:
            return {"source": FLEET_PIPX_INVENTORY_SOURCE,
                    "reason": f"pipx executable missing; cannot inventory {venvs}: {exc}"}
    return None


def fleet_record_missing_pipx_gap(exc, gaps):
    """Record missing pipx evidence while retaining unrelated launch failures."""
    if exc.filename == FLEET_PIPX_INVENTORY_COMMAND[0]:
        gap = fleet_missing_pipx_inventory_gap()
    else:
        gap = {"source": FLEET_PIPX_INVENTORY_SOURCE, "reason": f"inventory unavailable: {exc}"}
    if gap:
        gaps.append(gap)


def fleet_unique_installation_candidates(candidates):
    """Deduplicate installations by absolute interpreter path."""
    unique = {}
    for candidate in candidates:
        executable = str(pathlib.Path(candidate["python_executable"]).absolute())
        unique.setdefault(executable, {**candidate, "python_executable": executable})
    return list(unique.values())


def discover_host_spendguard_installations(cli_paths=None, pipx_document=None):
    """Discover PATH and pipx installations without guessing logical identity; resolved interpreter path is identity."""
    isolated_test = bool(os.environ.get(FLEET_TEST_ISOLATION_ENV))
    gaps = []
    if cli_paths is None:
        if isolated_test:
            cli_paths = []
        else:
            result = subprocess.run(["which", "-a", "spendguard"], capture_output=True, text=True, check=False)
            if result.returncode and (result.returncode != FLEET_WHICH_NO_INSTALLATIONS_EXIT_CODE
                                      or result.stderr or result.stdout):
                raise RuntimeError(f"PATH installation inventory failed: {result.stderr or result.stdout}")
            cli_paths = [line for line in result.stdout.splitlines() if line]
    if pipx_document is None:
        if isolated_test:
            pipx_document = {}
        else:
            try:
                result = subprocess.run(FLEET_PIPX_INVENTORY_COMMAND,
                                        capture_output=True, text=True, check=False)
                if result.returncode:
                    gaps.append({"source": FLEET_PIPX_INVENTORY_SOURCE,
                                 "reason": f"inventory failed: {result.stderr or result.stdout}"})
                    pipx_document = {}
                else:
                    pipx_document = json.loads(result.stdout)
            except FileNotFoundError as exc:
                fleet_record_missing_pipx_gap(exc, gaps)
                pipx_document = {}
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                gaps.append({"source": FLEET_PIPX_INVENTORY_SOURCE,
                             "reason": f"inventory unavailable: {exc}"})
                pipx_document = {}
    candidates = []
    for cli_path in cli_paths:
        try:
            first_line = pathlib.Path(cli_path).read_text().splitlines()[0]
        except (OSError, UnicodeError, IndexError) as exc:
            raise RuntimeError(f"installation {cli_path} could not be inventoried: {exc}") from exc
        if first_line.startswith("#!"):
            candidates.append({"source": str(pathlib.Path(cli_path).resolve()),
                               "python_executable": first_line[2:].strip().split()[0]})
        else:
            raise RuntimeError(f"installation {cli_path} has no interpreter shebang; identity unproven")
    for package in (pipx_document.get("venvs") or {}).values():
        metadata = package.get("metadata") or {}
        main_package = metadata.get("main_package") or {}
        if main_package.get("package") != "llm-spendguard":
            continue
        venv_dir = main_package.get("package_or_url") or package.get("venv_dir")
        if venv_dir:
            candidates.append({"source": FLEET_PIPX_INVENTORY_SOURCE,
                               "python_executable": str(pathlib.Path(venv_dir) / "bin" / "python")})
        else:
            raise RuntimeError("pipx spendguard installation has no interpreter location; identity unproven")
    return {"installations": fleet_unique_installation_candidates(candidates), "gaps": gaps}


def verify_and_refresh_registered_interpreters(apply=False):
    """Touch every registered deployment and prove version + catalog freshness after isolated refresh attempts."""
    from spendguard.platform._version import __version__
    from .. import pricing
    repo_root = pathlib.Path(__file__).resolve().parents[3]
    try:
        rows = registered_interpreters()
    except Exception as exc:
        registry_failure = {"python_executable": None,
                            "error": "could not read authoritative registry: %s" % str(exc)[:500]}
        return {"N_total": 0, "N_updated": 0, "N_verified_fresh": 0, "updated": [],
                "verified_fresh": [], "failed": [registry_failure], "complete": False}
    updated, verified_fresh, failed, pinned = [], [], [], []
    for row in rows:
        executable = pathlib.Path(row["python_executable"])
        try:
            from .setup import expected_venv_version, read_venv_version_pin
            venv = pathlib.Path(row.get("venv_root") or executable.parent.parent)
            expected = expected_venv_version(venv, __version__)
            pin = read_venv_version_pin(venv)
            before = _consumer_install_state(executable, repo_root, expected)
            fresh_before = _consumer_install_is_verified_fresh(
                before, expected, before.get("catalog_verified") if pin is not None else pricing.PRICING_VERIFIED)
            if apply and pin is None and not fresh_before and before.get("state") != "pathinjected_managed":
                _refresh_editable_install(executable, repo_root)
                updated.append(str(executable))
            after = _consumer_install_state(executable, repo_root, expected)
            if _consumer_install_is_verified_fresh(
                    after, expected, after.get("catalog_verified") if pin is not None else pricing.PRICING_VERIFIED):
                verified_fresh.append(str(executable))
                if pin is not None:
                    pinned.append({"python_executable": str(executable), "pinned_version": pin})
            elif pin is not None:
                failed.append({"python_executable": str(executable), "pinned_version": pin,
                               "error": f"pinned version {pin}, installed version {after.get('metadata_version') or 'missing'}"})
            else:
                failed.append({"python_executable": str(executable), "state": after.get("state"),
                               "catalog_verified": after.get("catalog_verified")})
        except Exception as exc:
            failed.append({"python_executable": str(executable), "error": str(exc)[:500]})
    return {"N_total": len(rows), "N_updated": len(updated), "N_verified_fresh": len(verified_fresh),
            "updated": updated, "verified_fresh": verified_fresh, "pinned": pinned, "failed": failed,
            "complete": len(verified_fresh) == len(rows) and not failed}


def fleet_summary():
    """One dict for `spendguard fleet` / doctor, including any identity-verification gap. $0."""
    inventory = running_consumers(include_gone=True)
    procs = [row for row in inventory if row["liveness"] != _FLEET_PID_GONE]
    gone_count = len(inventory) - len(procs)
    g = platform_accessors.resolve_green_pointer() or {}
    try:
        retired = fleet_retired_identity_count(CONSUMER_TABLE_NAME)
    except Exception as exc:
        retired = None
        procs.append({"pid": 0, "liveness": _FLEET_PID_UNVERIFIABLE, "identity_verified": False,
                      "stale": None, "classification": "UNREVIEWED",
                      "error": f"fleet retirement audit enumeration failed: {exc}"})
    return {"green": g.get("short") or g.get("sha"),
            "n": sum(1 for p in procs if p.get("classification") != "UNREVIEWED"),
            "stale": sum(1 for p in procs if p.get("stale")),
            "unverifiable": sum(1 for p in procs if not p.get("identity_verified")),
            "converged": sum(1 for p in procs if p.get("stale") is False),
            "real_stragglers": sum(1 for p in procs if p.get("stale") is True),
            "retired_dead": retired, "stale_rows_awaiting_prune": gone_count,
            "unreviewed": sum(1 for p in procs if p.get("stale") is None), "consumers": procs}


from . import platform_accessors as _platform_accessors

_platform_accessors.set_consumer_install_drift_resolver(lambda *args, **kwargs: consumer_install_drift(*args, **kwargs))
_platform_accessors.set_enforcing_interpreter_registration_status_resolver(
    lambda *args, **kwargs: enforcing_interpreter_registration_status(*args, **kwargs)
)
_platform_accessors.set_reconcile_registered_host_installations_resolver(
    lambda *args, **kwargs: reconcile_registered_host_installations(*args, **kwargs)
)
_platform_accessors.set_record_enforcing_interpreter_registration_failure_resolver(
    lambda *args, **kwargs: record_enforcing_interpreter_registration_failure(*args, **kwargs)
)
_platform_accessors.set_consumer_registered_here_resolver(lambda: _registered_pid == os.getpid())
_platform_accessors.set_register_consumer_resolver(lambda *args, **kwargs: register_consumer(*args, **kwargs))
_platform_accessors.set_register_enforcing_interpreter_resolver(
    lambda *args, **kwargs: register_enforcing_interpreter(*args, **kwargs)
)
_platform_accessors.set_interpreter_retirement_candidate_resolver(_fleet_interpreter_path_is_missing)
_platform_accessors.set_registered_interpreters_resolver(
    lambda *args, **kwargs: registered_interpreters(*args, **kwargs)
)
_platform_accessors.set_running_consumers_resolver(lambda *args, **kwargs: running_consumers(*args, **kwargs))
_platform_accessors.set_discover_host_spendguard_installations_resolver(
    lambda *args, **kwargs: discover_host_spendguard_installations(*args, **kwargs)
)


LAUNCHD_HEALTH_TIMEOUT_SECONDS = 3
LAUNCHD_HEALTH_PLUTIL_COMMAND = "plutil"
LAUNCHD_HEALTH_PLIST_CONVERSION_TIMEOUT_SECONDS = 15
LAUNCHD_HEALTH_FRESHNESS_MULTIPLIER = 2
LAUNCHD_HEALTH_DIRECTORY_PARTS = ("Library", "LaunchAgents")
LAUNCHD_HEALTH_PLIST_SUFFIX = ".plist"
LAUNCHD_HEALTH_EXIT_FIELD = "last exit code"
LAUNCHD_HEALTH_PID_FIELD = "pid"
LAUNCHD_HEALTH_RUNS_FIELD = "runs"
LAUNCHD_HEALTH_OBSERVATIONS_FILENAME = "launchd-health-observations.json"
LAUNCHD_HEALTH_CHURN_WINDOW_SECONDS = 5 * 60
LAUNCHD_HEALTH_CHURN_RESTARTS = 3
LAUNCHD_HEALTH_CHURN_STABILITY_SECONDS = 5 * 60
LAUNCHD_HEALTH_OBSERVATION_LIMIT = 1024
LAUNCHD_HEALTH_EX_CONFIG = 78
LAUNCHD_HEALTH_SECONDS_PER_HOUR = 60 * 60
LAUNCHD_HEALTH_SECONDS_PER_DAY = 24 * LAUNCHD_HEALTH_SECONDS_PER_HOUR
LAUNCHD_HEALTH_BOUNDED_LOG_OPTION = "--bounded-log"


def launchd_health_owned_labels(registry=None):
    """Collect the package's declared labels, including periodic and sync writers."""
    from . import launchd_labels as launchd_health_labels, schedule as launchd_health_schedule
    declared = {value for name, value in vars(launchd_health_labels).items()
                if name.endswith("_LAUNCHD_LABEL") and isinstance(value, str)}
    declared.update(job["Label"] for job in (registry if registry is not None else periodic_launchd_job_registry()))
    declared.add(launchd_health_schedule.LABEL)
    return declared


def launchd_health_interval(plist):
    """Resolve intervals with an unambiguous daily calendar cadence."""
    interval = plist.get("StartInterval")
    if isinstance(interval, (int, float)) and interval > 0:
        return float(interval)
    calendar = plist.get("StartCalendarInterval")
    if isinstance(calendar, dict) and set(calendar) <= {"Hour", "Minute"}:
        if "Hour" in calendar:
            return LAUNCHD_HEALTH_SECONDS_PER_DAY
        if "Minute" in calendar:
            return LAUNCHD_HEALTH_SECONDS_PER_HOUR
    return None


def launchd_health_exit_and_pid(label, uid, timeout):
    """Read last exit and live PID from the same launchd observation."""
    try:
        result = host_scheduler.read_launchd_job_print(uid, label, timeout)
    except (OSError, subprocess.TimeoutExpired, host_scheduler.HostSchedulerExecutionRefused) as error:
        return None, f"launchctl unavailable: {error}", None
    if result.returncode:
        return None, f"launchctl print failed: {result.stderr.strip() or result.returncode}", None
    exit_code, error, pid, runs = None, "last exit code absent from launchctl output", None, None
    for line in result.stdout.splitlines():
        key, separator, value = line.strip().partition(" = ")
        if separator and key == LAUNCHD_HEALTH_EXIT_FIELD:
            try:
                exit_code, error = int(value), None
            except ValueError:
                error = f"unrecognized last exit code: {value}"
        if separator and key == LAUNCHD_HEALTH_PID_FIELD:
            try:
                parsed_pid = int(value)
                pid = parsed_pid if parsed_pid > 0 else None
            except ValueError:
                pass
        if separator and key == LAUNCHD_HEALTH_RUNS_FIELD:
            try:
                runs = int(value)
                if runs < 0:
                    runs = None
            except ValueError:
                pass
    return exit_code, error, pid, runs


def launchd_health_record_run_observation(label, uid, now, runs, pid, interval, exit_code=None):
    """Persist bounded counter observations; resets and clock changes restart the evidence window."""
    if runs is None or fcntl is None:
        return None
    churn_window = float(config._cfg_get("launchd_health", "churn_window_seconds", LAUNCHD_HEALTH_CHURN_WINDOW_SECONDS))
    churn_threshold = int(config._cfg_get("launchd_health", "churn_restart_threshold", LAUNCHD_HEALTH_CHURN_RESTARTS))
    churn_stability = float(config._cfg_get("launchd_health", "churn_stability_seconds", LAUNCHD_HEALTH_CHURN_STABILITY_SECONDS))
    if churn_window <= 0 or churn_threshold <= 0 or churn_stability <= 0:
        raise ValueError("launchd health churn settings must be positive")
    path = pathlib.Path(config.HOME) / LAUNCHD_HEALTH_OBSERVATIONS_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            observations = json.loads(path.read_text())
        except FileNotFoundError:
            observations = {}
        if not isinstance(observations, dict):
            raise ValueError("launchd observation JSON must be an object")
        key = f"{uid}:{label}"
        previous = observations.get(key)
        if key in observations and not isinstance(previous, dict):
            raise ValueError("invalid launchd observation entry")
        if previous is not None:
            numeric_fields = ("runs", "observed_at", "activity_at", "window_at", "window_runs", "pid_at",
                              "last_restart_at", "last_exit_observed_at")
            for field in numeric_fields:
                if field not in previous and field in ("last_restart_at", "last_exit_observed_at"):
                    continue
                value = previous.get(field)
                try:
                    valid = (type(value) is int and value >= 0 if field in ("runs", "window_runs")
                             else type(value) in (int, float) and math.isfinite(value))
                except OverflowError:
                    valid = False
                if not valid:
                    raise ValueError(f"invalid launchd observation field {field}")
            for field in ("churn_detected", "churn_uncertain", "activity_uncertain", "pid_stable"):
                if field in previous and not isinstance(previous[field], bool):
                    raise ValueError(f"invalid launchd observation field {field}")
            for field in ("pid", "last_exit_code"):
                if field in previous and previous[field] is not None and type(previous[field]) is not int:
                    raise ValueError(f"invalid launchd observation field {field}")
        if previous is not None and (now < previous["observed_at"] or runs < previous["runs"]):
            # A reset cannot prove recovery: retain the warning and restart its stability clock.
            previous = {**previous, "runs": runs, "observed_at": now, "window_at": now,
                        "window_runs": runs, "last_restart_at": now, "pid": pid, "pid_at": now}
        if previous is None:
            current = {"runs": runs, "observed_at": now, "activity_at": now,
                       "window_at": now, "window_runs": runs, "pid": pid, "pid_at": now,
                       "churn_detected": False, "activity_uncertain": True, "last_restart_at": now}
        else:
            current = dict(previous)
            elapsed = now - previous["window_at"]
            restarted = runs != previous["runs"] or pid != previous["pid"]
            if restarted:
                current["last_restart_at"] = now
            last_restart = current.get("last_restart_at", previous["observed_at"])
            sparse_restarts = (runs != previous["runs"] and
                               now - previous["observed_at"] > churn_window)
            boundary_uncertain = (elapsed > churn_window and
                                  runs > previous["window_runs"] and
                                  now - previous["observed_at"] <= churn_window)
            current["churn_uncertain"] = (sparse_restarts or boundary_uncertain or
                (previous.get("churn_uncertain", False) and
                 (pid is None or now - last_restart < churn_stability)))
            newly_churning = runs - previous["window_runs"] >= churn_threshold * max(1, elapsed / churn_window)
            current["churn_detected"] = (newly_churning or
                (previous.get("churn_detected", False) and
                 (pid is None or now - last_restart < churn_stability)))
            if runs != previous["runs"]:
                current["activity_at"] = now
                current["activity_uncertain"] = (interval is not None and
                    now - previous["observed_at"] > LAUNCHD_HEALTH_FRESHNESS_MULTIPLIER * interval)
            if pid != previous["pid"]:
                current["pid_at"] = now
            if now - previous["window_at"] > churn_window:
                current["window_at"], current["window_runs"] = now, runs
            current.update(runs=runs, observed_at=now, pid=pid)
            current["pid_stable"] = pid is not None and now - last_restart >= churn_stability
        if exit_code is not None and (previous is None or previous.get("last_exit_code") != exit_code):
            current.update(last_exit_code=exit_code, last_exit_observed_at=now)
        observations[key] = current
        if len(observations) > LAUNCHD_HEALTH_OBSERVATION_LIMIT:
            oldest = min((entry for entry in observations if entry != key),
                         key=lambda entry: observations[entry]["observed_at"])
            del observations[oldest]
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            temporary = pathlib.Path(stream.name)
            try:
                json.dump(observations, stream)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
        try:
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return current if previous is not None else None


def launchd_health_freshness_evidence(label, plist):
    """Use bounded log mtime after a zero exit; logs also record failed attempts.

    These logs can also be written by manual invocations, so their timestamp does not
    independently prove launchd provenance. No other job output is assumed reliable.
    """
    if label == LEAK_CACHE_REFRESH_LAUNCHD_LABEL:
        # Other callers also update the cache, so it does not establish a job success.
        return None, "cache marker is shared with other callers; job success unproven"
    bounded_labels = {ORPHAN_REAP_LAUNCHD_LABEL, QUEUE_MANAGE_LAUNCHD_LABEL,
                      LANE_LEAK_TRIPWIRE_LAUNCHD_LABEL}
    if label in bounded_labels:
        arguments = plist.get("ProgramArguments", [])
        try:
            index = arguments.index(LAUNCHD_HEALTH_BOUNDED_LOG_OPTION)
            return (pathlib.Path(arguments[index + 1]).stat().st_mtime,
                    "attempt log and zero exit do not establish logical success")
        except (ValueError, IndexError, OSError, TypeError) as error:
            return None, f"bounded log unavailable: {error}"
    return None, "no reliable success marker recorded; logical success unproven"


def launchd_health_recorded_skip(label, plist):
    """Recognize the sync command's structured deliberate skip record, if present."""
    from . import schedule as launchd_health_schedule
    if label != launchd_health_schedule.LABEL:
        return None
    try:
        lines = pathlib.Path(plist["StandardOutPath"]).read_text().splitlines()
        for line in reversed(lines):
            prefix, separator, payload = line.partition(": ")
            if separator and prefix == "sync":
                record = ast.literal_eval(payload)
                return record.get("skipped") if isinstance(record, dict) else None
    except (OSError, KeyError, ValueError, SyntaxError, TypeError):
        return None
    return None


def launchd_health_sync_phase_detail(label, pid, now):
    """Describe a phase only when it belongs to the observed scheduled process."""
    from . import schedule as launchd_health_phase_schedule
    if label != launchd_health_phase_schedule.LABEL:
        return ""
    try:
        record = json.loads(config.saas_state_path().read_text())["sync_phase"]
        started = record["started_at"]
        finished = record["finished_at"]
        if (record["pid"] == pid
                and isinstance(started, (int, float)) and math.isfinite(started)
                and started <= now and isinstance(record["phase"], str) and record["phase"]
                and record.get("create_time") is not None
                and _classify_fleet_pid_identity(pid, record["create_time"], record.get("psutil_version")) == _FLEET_PID_VERIFIED_LIVE):
            if finished is None:
                return f"; phase {record['phase']} running for {int(now - started)}s"
            if isinstance(finished, (int, float)) and math.isfinite(finished) and started <= finished <= now:
                return f"; between phases, after {record['phase']}"
    except Exception:
        pass
    return "; phase unknown"


def launchd_health_inspect_job(label, plist, uid, now, timeout, declaration=None):
    """Inspect one installed plist and report the strongest available evidence."""
    interval = launchd_health_interval(plist)
    result = {"label": label, "interval_seconds": interval, "status": "UNKNOWN"}
    args = plist.get("ProgramArguments")
    if not isinstance(args, list) or not args or not isinstance(args[0], str):
        return {**result, "detail": "ProgramArguments[0] unavailable"}
    if not pathlib.Path(args[0]).exists():
        return {**result, "status": "RED", "detail": f"executable missing: {args[0]}",
                "remediation": "repair the executable path and reinstall the launch agent"}
    observation = launchd_health_exit_and_pid(label, uid, timeout)
    exit_code, error, pid = observation[:3]
    runs = observation[3] if len(observation) > 3 else None
    result["last_exit_code"] = exit_code
    try:
        timing = launchd_health_record_run_observation(label, uid, now, runs, pid, interval, exit_code)
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as observation_error:
        timing = None
        result["observation_error"] = f"launchd observation unavailable: {observation_error}"
    if timing is not None and exit_code in (None, 0):
        if plist.get("KeepAlive") and timing["churn_detected"]:
            return {**result, "status": "RED", "detail": "repeated launchd restarts observed"}
        if plist.get("KeepAlive") and timing.get("churn_uncertain", False):
            return {**result, "detail": "restart timing uncertain after an observation gap"}
        if plist.get("KeepAlive") and pid is not None and not timing.get("pid_stable", False):
            return {**result, "detail": "waiting for stable PID observation"}
    if timing is not None:
        if interval is not None and pid is not None and now - timing["pid_at"] > LAUNCHD_HEALTH_FRESHNESS_MULTIPLIER * interval:
            phase_detail = launchd_health_sync_phase_detail(label, pid, now)
            return {**result, "status": "RED", "detail": f"scheduled run appears hung{phase_detail}"}
        if interval is not None and now - timing["activity_at"] > LAUNCHD_HEALTH_FRESHNESS_MULTIPLIER * interval:
            return {**result, "status": "RED", "detail": "scheduled runs overdue"}
    if error:
        if error == "last exit code absent from launchctl output" and plist.get("KeepAlive"):
            if pid is not None and timing is not None:
                return {**result, "status": "OK", "detail": f"running (pid {pid}); no prior exit recorded"}
        return {**result, "detail": error}
    skip = launchd_health_recorded_skip(label, plist)
    if skip:
        result["skip"] = skip
    if exit_code != 0:
        if (plist.get("KeepAlive") and pid is not None and timing is not None
                and timing.get("pid_stable", False) and not timing.get("churn_detected", False)
                and not timing.get("churn_uncertain", False)):
            return {**result, "status": "OK", "detail": f"running (pid {pid}); recovered after last exit {exit_code} observed at {timing.get('last_exit_observed_at', now)}"}
        declaration = declaration or {}
        meaning = declaration.get("ExitMeanings", {}).get(exit_code)
        if meaning:
            readiness, description = meaning
            log_path = declaration["LogPath"]
            command = declaration["CheckCommand"]
            status = "RED" if readiness == "FAIL" else "UNKNOWN"
            return {**result, "status": status, "detail": f"{description}; inspect {log_path}; run {command}"}
        decoded = " (EX_CONFIG: configuration error)" if exit_code == LAUNCHD_HEALTH_EX_CONFIG else ""
        detail = f"last exit {exit_code}{decoded}"
        if declaration.get("LogPath"):
            detail += f"; inspect {declaration['LogPath']}"
        if declaration.get("CheckCommand"):
            detail += f"; run {declaration['CheckCommand']}"
        return {**result, "status": "RED", "detail": detail,
                "remediation": "inspect the job output and repair its configuration before restarting it"}
    if plist.get("KeepAlive") and pid is not None and timing is None:
        return {**result, "status": "UNKNOWN", "detail": "restart history requires another observation"}
    if plist.get("KeepAlive") and pid is not None:
        return {**result, "status": "OK", "detail": f"running (pid {pid}); last exit 0"}
    success, gap = launchd_health_freshness_evidence(label, plist)
    result["last_success"] = success if not gap else None
    if gap and success is not None and interval is not None and now - success > LAUNCHD_HEALTH_FRESHNESS_MULTIPLIER * interval:
        return {**result, "status": "RED", "detail": "last recorded attempt is stale; logical success unproven"}
    if gap or interval is None:
        status = ("OBSERVED" if interval is not None and timing is not None
                  and not timing.get("activity_uncertain", True) else "UNKNOWN")
        return {**result, "status": status, "detail": f"last exit 0; {gap or 'job has no supported periodic schedule'}"}
    if now - success > LAUNCHD_HEALTH_FRESHNESS_MULTIPLIER * interval:
        return {**result, "status": "RED", "detail": "last successful run is stale",
                "remediation": "inspect the job output and restart the launch agent"}
    if timing is None or timing.get("activity_uncertain", True):
        return {**result, "status": "UNKNOWN", "detail": "recent launchd run is not independently established"}
    return {**result, "status": "OK", "detail": "last successful run is fresh"}


def launchd_health_read_plist(path):
    """Read with CoreFoundation on macOS, matching launchd's plist parser."""
    if sys.platform != "darwin":
        with path.open("rb") as stream:
            return plistlib.load(stream)
    executable = shutil.which(LAUNCHD_HEALTH_PLUTIL_COMMAND)
    if executable is None:
        raise FileNotFoundError(f"{LAUNCHD_HEALTH_PLUTIL_COMMAND} unavailable")
    converted = subprocess.run(
        [executable, "-convert", "binary1", "-o", "-", str(path)],
        capture_output=True, check=True, timeout=LAUNCHD_HEALTH_PLIST_CONVERSION_TIMEOUT_SECONDS,
    )
    return plistlib.loads(converted.stdout)


def launchd_host_health(agents_dir=None, uid=None, now=None, timeout=LAUNCHD_HEALTH_TIMEOUT_SECONDS):
    """Inventory fleet and sync jobs with declared installers, without modifying the host scheduler.

    Labels installed by optional paths are not reported as missing.
    """
    directory = pathlib.Path(agents_dir) if agents_dir is not None else (
        host_scheduler.host_scheduler_redirect() or pathlib.Path.home().joinpath(*LAUNCHD_HEALTH_DIRECTORY_PARTS))
    uid = os.getuid() if uid is None else uid
    # This is compared with job artifact modification times.
    now = time.time() if now is None else now
    from . import schedule as health_schedule
    registry = periodic_launchd_job_registry()
    declarations = {job["Label"]: job for job in registry}
    declarations[health_schedule.LABEL] = {"Label": health_schedule.LABEL, "InstallCommand": "spendguard schedule"}
    labels = launchd_health_owned_labels(registry)
    prefixes = {label.rpartition(".")[0] + "." for label in labels}
    jobs = []
    from .full_snapshot_retention import snapshot_retention_deferral_health
    retention_health = snapshot_retention_deferral_health(now)
    if retention_health:
        jobs.append(retention_health)
    try:
        if not directory.is_dir():
            status = "RED" if any(job["status"] == "RED" for job in jobs) else "UNKNOWN"
            return {"status": status, "jobs": jobs, "detail": f"LaunchAgents directory unavailable: {directory}"}
        paths = sorted(directory.glob(f"*{LAUNCHD_HEALTH_PLIST_SUFFIX}"))
        for path in paths:
            filename_owned = path.stem in labels or any(path.stem.startswith(prefix) for prefix in prefixes)
            try:
                plist = launchd_health_read_plist(path)
                label = plist.get("Label", path.stem)
                if label not in labels and not any(label.startswith(prefix) for prefix in prefixes):
                    continue
                jobs.append(launchd_health_inspect_job(label, plist, uid, now, timeout, declarations.get(label)))
            except (OSError, ValueError, plistlib.InvalidFileException, TypeError, AttributeError,
                    ExpatError, subprocess.SubprocessError) as error:
                if filename_owned:
                    jobs.append({"label": path.stem, "status": "UNKNOWN", "detail": f"plist unavailable: {error}"})
    except OSError as error:
        status = "RED" if any(job["status"] == "RED" for job in jobs) else "UNKNOWN"
        return {"status": status, "jobs": jobs, "detail": f"inventory unavailable: {error}"}
    present = {path.stem for path in paths}
    for label, declaration in declarations.items():
        if label not in present:
            jobs.append({"label": label, "status": "RED", "installed": False,
                         "detail": f"not installed — run `{declaration['InstallCommand']}`"})
    status = next((state for state in ("RED", "UNKNOWN", "OBSERVED")
                   if any(job["status"] == state for job in jobs)), "OK")
    return {"status": status, "jobs": jobs}


def launchd_receipt_health():
    """Render the job inventory as a compact receipt status."""
    try:
        result = launchd_host_health()
        groups = []
        for status in ("RED", "UNKNOWN", "OBSERVED"):
            affected = [f"{job['label']} ({job.get('detail', 'no detail')})" for job in result["jobs"]
                        if job["status"] == status]
            if affected:
                groups.append(f"{status}: {', '.join(affected)}")
        suffix = f" — {'; '.join(groups)}" if groups else ""
        return f"launchd {result['status']}{suffix}"
    except Exception as error:
        return f"launchd UNKNOWN — check failed ({type(error).__name__})"


_platform_accessors.set_launchd_host_health_resolver(launchd_host_health)
_platform_accessors.set_missing_leak_cache_refresh_job_resolver(missing_leak_cache_refresh_job)
_platform_accessors.set_launchd_receipt_health_resolver(launchd_receipt_health)
