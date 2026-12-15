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
RECLAIM_SECONDS_PER_HOUR = 60 * 60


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


def _reclaim_execution_reference(database, execution_dir, *, candidate=None, now=None, owner_id=None):
    from spendguard.manage.token_operations import DELEGATE_JOB_LOST_STATE
    from spendguard.manage.token_operations import EXECUTION_STATE_FILENAME, EXECUTION_TERMINAL_STATES

    lost = reclaim_lost_job_states(database, owner_id or execution_dir.name)
    state_path = execution_dir / EXECUTION_STATE_FILENAME
    if not state_path.exists():
        raise ReclaimReferenceUnknown(f"execution state missing: {state_path}")
    record = json.loads(state_path.read_text(encoding="utf-8"))
    if record["state"] == DELEGATE_JOB_LOST_STATE:
        lost = True
    elif record["state"] not in EXECUTION_TERMINAL_STATES and not lost:
        raise ReclaimReferenceRefusal(f"unsettled execution: {record['state']}")
    if lost:
        if candidate is None or now is None or not reclaim_abandonment_age_reason(candidate[0], candidate[1], now):
            raise ReclaimReferenceUnknown("delegate job owner was lost")
    return lost


def reclaim_lost_job_states(database, execution_id):
    """Refuse unsettled job rows and report whether any owner was lost."""
    from spendguard.manage.token_operations import DELEGATE_JOB_LOST_STATE, DELEGATE_JOB_TERMINAL_STATES
    lost = False
    for state in _reclaim_job_states(database, execution_id):
        if state == DELEGATE_JOB_LOST_STATE:
            lost = True
        elif state not in DELEGATE_JOB_TERMINAL_STATES:
            raise ReclaimReferenceRefusal(f"unsettled delegate job: {state}")
    return lost


def reclaim_abandonment_age_reason(home, path, now):
    """Return the configured abandonment explanation only for an entirely old tree."""
    from spendguard.store.configuration.config_accessors import RECLAIM_DELEGATE_ABANDONMENT_AGE_HOURS_DEFAULT

    hours = float(reclaim_home_config_value(home, 'safety', 'reclaim.delegate_abandonment_age_hours',
                                            RECLAIM_DELEGATE_ABANDONMENT_AGE_HOURS_DEFAULT))
    if hours <= 0:
        raise ValueError('delegate abandonment age must be positive')
    if reclaim_tree_under_age(path, now.timestamp() - hours * RECLAIM_SECONDS_PER_HOUR):
        return None
    return f'abandoned (older than {hours:g} hours)'


def reclaim_tree_under_age(path, cutoff):
    """Check every entry without following symlinks, including dangling links."""
    def raise_reclaim_age_walk_error(error):
        raise error

    if path.lstat().st_mtime >= cutoff:
        return True
    for root, directories, files in os.walk(path, followlinks=False, onerror=raise_reclaim_age_walk_error):
        if any((Path(root) / name).lstat().st_mtime >= cutoff for name in (*directories, *files)):
            return True
    return False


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


def _reclaim_registered_worktree(path, *, allow_dirty=False):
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
    if allow_dirty:
        return primary
    reclaim_registered_worktree_cleanliness(path)
    return primary


def reclaim_registered_worktree_cleanliness(path):
    """Refuse unarchived local content or commits in a registered worktree."""
    if _reclaim_git_output(path, "ls-files", "--others", "--exclude-standard", "-z") or _reclaim_git_output(
        path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z"
    ):
        raise ReclaimReferenceRefusal("registered worktree has untracked or ignored content")
    if _reclaim_git_output(path, "status", "--porcelain", "--untracked-files=all"):
        raise ReclaimReferenceRefusal("registered worktree has uncommitted work")
    if _reclaim_git_output(path, "rev-list", "HEAD", "--not", "--branches", "--tags", "--remotes"):
        raise ReclaimReferenceRefusal("registered worktree has unpatched commits")




def _reclaim_worktree_reference(home, database, journal, path, now):
    from spendguard.manage.token_operations import DELEGATE_WORKTREE_METADATA_FILENAME

    if not journal.exists():
        _reclaim_registered_worktree(path)
        raise ReclaimReferenceUnknown(f"worktree journal missing: {journal}")
    matched = False
    for sidecar in journal.glob(f"*/{DELEGATE_WORKTREE_METADATA_FILENAME}"):
        metadata = json.loads(sidecar.read_text(encoding="utf-8"))
        if Path(metadata["path"]).expanduser().resolve() != path.resolve():
            continue
        matched = True
        abandoned = _reclaim_execution_reference(database, sidecar.parent, candidate=(home, path), now=now)
        _reclaim_registered_worktree(path, allow_dirty=abandoned)
        if abandoned:
            continue
        reclaim_worktree_retention_reference(metadata, sidecar, now)
    if not matched:
        _reclaim_registered_worktree(path)
        raise ReclaimReferenceUnknown(f"worktree owner record missing: {path}")


def reclaim_worktree_retention_reference(metadata, sidecar, now):
    """Enforce the recorded retention deadline and patch capture."""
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
            _reclaim_execution_reference(database, path, candidate=(Path(home), path), now=now)
        elif location == "delegate_worktrees":
            _reclaim_worktree_reference(Path(home), database, journal, path, now)
    except (ReclaimReferenceRefusal, ReclaimReferenceUnknown):
        raise
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        raise ReclaimReferenceUnknown(f"delegate reference evidence unavailable: {error}") from error


def reclaim_delegate_abandonment(home, path, now):
    """Describe an old lost-owner item after validating all its owners."""
    database, journal = _reclaim_owner_locations(Path(home))
    location = classify_reclaim_delegate_location(home, path)
    if location == 'delegate_executions':
        lost = _reclaim_execution_reference(database, path, candidate=(home, path), now=now)
    elif location == 'delegate_worktrees':
        from spendguard.manage.token_operations import DELEGATE_WORKTREE_METADATA_FILENAME
        lost = False
        for sidecar in journal.glob(f'*/{DELEGATE_WORKTREE_METADATA_FILENAME}'):
            metadata = json.loads(sidecar.read_text(encoding='utf-8'))
            if Path(metadata['path']).expanduser().resolve() == path.resolve():
                lost |= _reclaim_execution_reference(database, sidecar.parent, candidate=(home, path), now=now)
    else:
        return None
    return reclaim_abandonment_age_reason(home, path, now) if lost else None
