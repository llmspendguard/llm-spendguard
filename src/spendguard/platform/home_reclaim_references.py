"""Read delegate ownership evidence before reclaiming home artifacts."""
from __future__ import annotations

import json
import re
import os
from pathlib import Path
import sqlite3
import subprocess


RECLAIM_RENAMED = "RENAMED"
RECLAIM_REMOVING = "REMOVING"
RECLAIM_REGISTRATION_PENDING = "REGISTRATION-PENDING"
RECLAIM_RESTORE_BLOCKED = "RESTORE-BLOCKED"

RECLAIM_PENDING_PREFIX = ".reclaim-pending-"


class ReclaimReferenceRefusal(RuntimeError):
    """A known live reference protects a candidate."""


class ReclaimReferenceUnknown(RuntimeError):
    """The reference evidence could not be evaluated."""


def reclaim_cache_path_check(path, protection, refusal_type):
    """Preserve the original nested live-state protection for cache entries."""
    if path.name in set(protection["exact_names"]) or re.fullmatch(str(protection["live_state_pattern"]), path.name):
        raise refusal_type(f"live JSON state is protected: {path}")


def _reclaim_local_config_path(home, configured, default, *, relative_to_home=True):
    path = Path(configured).expanduser() if configured else home / default
    if not path.is_absolute() and relative_to_home:
        path = home / path
    path = path.resolve()
    if not path.is_relative_to(home):
        raise ReclaimReferenceUnknown(f"configured owner record outside reclaim home: {path}")
    return path


def reclaim_home_config_value(home, section, key, default):
    """Read settings from the home being reclaimed, independent of cached imports."""
    from spendguard.store.configuration import CONFIG_JSON

    config_path = home / CONFIG_JSON.name
    try:
        settings = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    if not isinstance(settings, dict) or not isinstance(settings.get(section, {}), dict):
        raise ValueError(f"invalid configuration in {config_path}")
    return settings.get(section, {}).get(key, default)


def _reclaim_owner_locations(home):
    from spendguard.manage.token_operations import DELEGATE_JOBS_DATABASE_FILENAME
    from spendguard.manage.token_operations import EXECUTION_STORE_DIRECTORY

    database = _reclaim_local_config_path(home, reclaim_home_config_value(home, "delegate", "jobs_db_path", None),
                                          DELEGATE_JOBS_DATABASE_FILENAME)
    journal = _reclaim_local_config_path(home, os.getenv("SPENDGUARD_EXECUTION_STORE") or
                                         reclaim_home_config_value(home, "delegate", "execution_store", None),
                                         EXECUTION_STORE_DIRECTORY, relative_to_home=False)
    return database, journal


def _reclaim_job_states(database, execution_id):
    if not database.exists():
        return []
    try:
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            return [row[0] for row in connection.execute(
                "SELECT state FROM delegate_jobs WHERE execution_id = ?", (execution_id,))]
    except sqlite3.Error as error:
        raise ReclaimReferenceUnknown(f"delegate job store unavailable: {error}") from error


def _reclaim_lost_job_has_codex_provider(database, execution_id):
    from spendguard.manage.token_operations.delegate_jobs import DELEGATE_JOB_CHILD_COMPLETION_PROVIDER
    from spendguard.manage.token_operations import DELEGATE_JOB_LOST_STATE

    try:
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            return connection.execute(
                "SELECT 1 FROM delegate_jobs WHERE execution_id = ? AND state = ? AND provider = ? LIMIT 1",
                (execution_id, DELEGATE_JOB_LOST_STATE, DELEGATE_JOB_CHILD_COMPLETION_PROVIDER),
            ).fetchone() is not None
    except sqlite3.Error as error:
        raise ReclaimReferenceUnknown(f"delegate job provider unavailable: {error}") from error


def _reclaim_execution_reference(database, execution_dir, *, execution_id=None, compact_record=False):
    from spendguard.manage.token_operations import DELEGATE_JOB_LOST_STATE, DELEGATE_JOB_TERMINAL_STATES
    from spendguard.manage.token_operations import EXECUTION_STATE_FILENAME, EXECUTION_TERMINAL_STATES

    job_states = _reclaim_job_states(database, execution_id or execution_dir.name)
    for state in job_states:
        if state == DELEGATE_JOB_LOST_STATE and not compact_record:
            raise ReclaimReferenceUnknown("delegate job owner was lost")
        if state not in DELEGATE_JOB_TERMINAL_STATES:
            raise ReclaimReferenceRefusal(f"unsettled delegate job: {state}")
    from spendguard.manage.token_operations import (
        delegate_record_member_exists, read_delegate_record_text,
    )
    state_path = execution_dir / EXECUTION_STATE_FILENAME
    if not delegate_record_member_exists(execution_dir, EXECUTION_STATE_FILENAME):
        raise ReclaimReferenceUnknown(f"execution state missing: {state_path}")
    record = json.loads(read_delegate_record_text(execution_dir, EXECUTION_STATE_FILENAME))
    if record["state"] == DELEGATE_JOB_LOST_STATE and not compact_record:
        raise ReclaimReferenceUnknown("execution owner was lost")
    if DELEGATE_JOB_LOST_STATE in job_states:
        if (record["state"] != DELEGATE_JOB_LOST_STATE
                or _reclaim_lost_job_has_codex_provider(database, execution_id or execution_dir.name)):
            raise ReclaimReferenceUnknown("delegate job loss may still be reconciled")
    if record["state"] not in EXECUTION_TERMINAL_STATES:
        raise ReclaimReferenceRefusal(f"unsettled execution: {record['state']}")
    if compact_record:
        from spendguard.manage.token_operations import (
            EXECUTION_EVENTS_FILENAME, EXECUTION_INFERENTIAL_AUTHORITY, durable_execution_has_live_process,
        )
        if durable_execution_has_live_process(record):
            raise ReclaimReferenceRefusal('execution process is still live')
        events = read_delegate_record_text(execution_dir, EXECUTION_EVENTS_FILENAME)
        terminal = [json.loads(line) for line in events.splitlines() if line.strip()]
        end = next((event for event in terminal if event.get('phase') == 'end'), None)
        if (end is None or end.get('state') != record['state']
                or 'exit_code' not in record or record['exit_code'] != end.get('exit_code')
                or record.get('terminal_authority') != end.get('terminal_authority', EXECUTION_INFERENTIAL_AUTHORITY)):
            raise ReclaimReferenceUnknown('terminal event missing or inconsistent with execution state')


def _reclaim_git_output(cwd, *args):
    process = subprocess.run(["git", "-C", os.fspath(cwd), *args], capture_output=True, check=False)
    if process.returncode:
        raise ReclaimReferenceUnknown(f"git reference check failed for {cwd}: "
                                      f"{process.stderr.decode(errors='replace').strip()}")
    return process.stdout


def reclaim_registered_worktree_locked(listing, path):
    """Read the lock flag belonging to this path in Git's porcelain records."""
    records = [record.split(b"\0") for record in listing.split(b"\0\0")]
    matching = [record for record in records if b"worktree " + os.fsencode(path) in record]
    if not matching:
        return None
    return any(field == b"locked" or field.startswith(b"locked ") for field in matching[0])


def _reclaim_registered_worktree(path):
    from spendguard.manage.token_operations import delegate_worktree_primary_cwd

    gitfile = path / ".git"
    if not gitfile.exists() and not gitfile.is_symlink():
        return None
    if gitfile.is_symlink() or not gitfile.is_file():
        raise ReclaimReferenceUnknown("could not evaluate: worktree registration unreadable")
    try:
        primary = delegate_worktree_primary_cwd(path)
    except (OSError, ValueError) as error:
        raise ReclaimReferenceUnknown("could not evaluate: worktree registration unreadable") from error
    listing = _reclaim_git_output(primary, "worktree", "list", "--porcelain", "-z")
    locked = reclaim_registered_worktree_locked(listing, path.resolve())
    if locked is None:
        raise ReclaimReferenceUnknown("could not evaluate: worktree registration unreadable")
    if locked:
        raise ReclaimReferenceRefusal("registered worktree is locked")
    if _reclaim_git_output(path, "ls-files", "--others", "--exclude-standard", "-z") or _reclaim_git_output(
        path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z"
    ):
        raise ReclaimReferenceRefusal("registered worktree has untracked or ignored content")
    if _reclaim_git_output(path, "status", "--porcelain", "--untracked-files=all"):
        raise ReclaimReferenceRefusal("registered worktree has uncommitted work")
    if _reclaim_git_output(path, "rev-list", "HEAD", "--not", "--branches", "--tags", "--remotes"):
        raise ReclaimReferenceRefusal("registered worktree has unpatched commits")
    return primary




def _reclaim_worktree_reference(database, journal, path, now):
    from spendguard.manage.token_operations import DELEGATE_WORKTREE_METADATA_FILENAME

    _reclaim_registered_worktree(path)
    if not journal.exists():
        raise ReclaimReferenceUnknown(f"worktree journal missing: {journal}")
    matched = False
    for sidecar in journal.glob(f"*/{DELEGATE_WORKTREE_METADATA_FILENAME}"):
        metadata = json.loads(sidecar.read_text(encoding="utf-8"))
        if Path(metadata["path"]).expanduser().resolve() != path.resolve():
            continue
        matched = True
        _reclaim_execution_reference(database, sidecar.parent)
        deadline = metadata.get("reclaim_not_before")
        if metadata.get("retained") and not deadline:
            raise ReclaimReferenceUnknown(f"retained worktree has no deadline: {sidecar}")
        if deadline:
            from datetime import datetime
            parsed = datetime.fromisoformat(deadline)
            if parsed.tzinfo is None:
                raise ReclaimReferenceUnknown(f"worktree deadline lacks timezone: {sidecar}")
            if now < parsed:
                raise ReclaimReferenceRefusal("worktree retention deadline not reached")
        if metadata.get("retained") and metadata.get("patch") is None:
            raise ReclaimReferenceRefusal("worktree patch has not been captured")
    if not matched:
        raise ReclaimReferenceUnknown(f"worktree owner record missing: {path}")



def classify_reclaim_delegate_location(home, path):
    """Identify the owning delegate root by resolved containment."""
    home = Path(home).resolve()
    _, journal = _reclaim_owner_locations(home)
    from spendguard.manage.token_operations import DELEGATE_WORKTREE_DIRECTORY
    worktrees = _reclaim_local_config_path(
        home, reclaim_home_config_value(home, "delegate", "worktree_root", None),
        DELEGATE_WORKTREE_DIRECTORY, relative_to_home=False,
    )
    resolved = path.resolve()
    if resolved != journal and resolved.is_relative_to(journal):
        return "delegate_executions"
    if resolved != worktrees and resolved.is_relative_to(worktrees):
        return "delegate_worktrees"
    return None


def inspect_reclaim_candidate(home, category, path, now):
    """Refuse known references and report unreadable reference evidence separately."""
    try:
        database, journal = _reclaim_owner_locations(Path(home).resolve())
        location = classify_reclaim_delegate_location(home, path)
        if location == "delegate_executions":
            if path.is_file():
                raise ReclaimReferenceRefusal('compacted execution archives are retained')
            _reclaim_execution_reference(database, path, compact_record=True)
        elif location == "delegate_worktrees":
            _reclaim_worktree_reference(database, journal, path, now)
    except (ReclaimReferenceRefusal, ReclaimReferenceUnknown):
        raise
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        raise ReclaimReferenceUnknown(f"delegate reference evidence unavailable: {error}") from error
