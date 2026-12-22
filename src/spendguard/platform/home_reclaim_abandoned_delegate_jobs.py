"""Evaluate and archive abandoned delegate reclaim candidates."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import uuid

from spendguard.platform.home_reclaim_tree_traversal import reclaim_walk_entries
from spendguard.platform.platform_accessors import sqlite_file_times

RECLAIM_SECONDS_PER_HOUR = 60 * 60
RECLAIM_ARCHIVE_DIRECTORY = ".reclaim-archive"
RECLAIM_ARCHIVE_TREE = "worktree.tar"
RECLAIM_ARCHIVE_BUNDLE = "commits.bundle"
RECLAIM_ARCHIVE_MANIFEST = "manifest.json"
RECLAIM_ARCHIVE_HASH_BLOCK_BYTES = 1024 * 1024


def reclaim_archive_digest(path):
    """Hash the complete archive object for later detached verification."""
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(RECLAIM_ARCHIVE_HASH_BLOCK_BYTES), b''):
            digest.update(block)
    return digest.hexdigest()


def archive_abandoned_reclaim_worktree(path, home, refs):
    """Save the complete worktree and reachable commits without following links."""
    ReclaimReferenceUnknown = refs.ReclaimReferenceUnknown
    archive_root = home / RECLAIM_ARCHIVE_DIRECTORY
    if archive_root.is_symlink():
        raise ReclaimReferenceUnknown('reclaim archive directory is a symlink')
    archive_root.mkdir(mode=0o700, exist_ok=True)
    archive = archive_root / uuid.uuid4().hex
    archive.mkdir(mode=0o700)
    tree, bundle = archive / RECLAIM_ARCHIVE_TREE, archive / RECLAIM_ARCHIVE_BUNDLE
    try:
        with tarfile.open(tree, 'x', dereference=False) as output:
            output.add(path, arcname='.')
        result = subprocess.run(['git', '-C', str(path), 'bundle', 'create', str(bundle), '--all', 'HEAD'],
                                capture_output=True, check=False)
        if result.returncode:
            raise ReclaimReferenceUnknown(f'worktree bundle failed: {result.stderr.decode(errors="replace")}')
        for saved in (tree, bundle):
            with saved.open('rb') as stream:
                os.fsync(stream.fileno())
        record = {'directory': str(archive), 'original': str(path),
                  'tree_sha256': reclaim_archive_digest(tree),
                  'bundle_sha256': reclaim_archive_digest(bundle)}
        with (archive / RECLAIM_ARCHIVE_MANIFEST).open('x') as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        for directory in (archive, archive_root, home):
            descriptor = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        return record
    except (OSError, tarfile.TarError, ReclaimReferenceUnknown):
        shutil.rmtree(archive)
        raise


def reclaim_abandoned_worktree_owner_reference(database, execution_dir, refs, *, candidate, now):
    ReclaimReferenceRefusal = refs.ReclaimReferenceRefusal
    from spendguard.manage.token_operations import DELEGATE_JOB_LOST_STATE
    from spendguard.manage.token_operations import EXECUTION_TERMINAL_STATES

    lost = reclaim_lost_job_states(database, execution_dir.name, refs)
    state = reclaim_abandoned_execution_state(execution_dir, refs)
    if state == DELEGATE_JOB_LOST_STATE:
        lost = True
    elif state not in EXECUTION_TERMINAL_STATES and not lost:
        raise ReclaimReferenceRefusal(f"unsettled execution: {state}")
    if lost and not reclaim_abandonment_age_reason(*candidate, now, refs):
        raise ReclaimReferenceRefusal(reclaim_waiting_label(candidate[0], refs))
    return lost


def reclaim_abandoned_execution_state(execution_dir, refs):
    """Read the recorded execution state or report missing owner evidence."""
    from spendguard.manage.token_operations import EXECUTION_STATE_FILENAME

    state_path = execution_dir / EXECUTION_STATE_FILENAME
    if not state_path.exists():
        raise refs.ReclaimReferenceUnknown(f"execution state missing: {state_path}")
    return json.loads(state_path.read_text(encoding="utf-8"))["state"]


def reclaim_execution_waiting_reason(home, path, now, database, refs):
    """Identify a young lost owner using the main reference-check ordering."""
    from spendguard.manage.token_operations import DELEGATE_JOB_LOST_STATE, DELEGATE_JOB_TERMINAL_STATES

    for state in refs._reclaim_job_states(database, path.name):
        if state == DELEGATE_JOB_LOST_STATE:
            return reclaim_waiting_label(home, refs) if not reclaim_abandonment_age_reason(home, path, now, refs) else None
        if state not in DELEGATE_JOB_TERMINAL_STATES:
            return None
    state = reclaim_abandoned_execution_state(path, refs)
    if state == DELEGATE_JOB_LOST_STATE and not reclaim_abandonment_age_reason(home, path, now, refs):
        return reclaim_waiting_label(home, refs)
    return None


def reclaim_lost_job_states(database, execution_id, refs):
    """Refuse unsettled job rows and report whether any owner was lost."""
    _reclaim_job_states = refs._reclaim_job_states
    ReclaimReferenceRefusal = refs.ReclaimReferenceRefusal
    from spendguard.manage.token_operations import DELEGATE_JOB_LOST_STATE, DELEGATE_JOB_TERMINAL_STATES
    lost = False
    for state in _reclaim_job_states(database, execution_id):
        if state == DELEGATE_JOB_LOST_STATE:
            lost = True
        elif state not in DELEGATE_JOB_TERMINAL_STATES:
            raise ReclaimReferenceRefusal(f"unsettled delegate job: {state}")
    return lost


def reclaim_abandonment_hours(home, refs):
    """Read and validate the configured abandonment interval."""
    reclaim_home_config_value = refs.reclaim_home_config_value
    from spendguard.platform.platform_accessors import RECLAIM_DELEGATE_ABANDONMENT_AGE_HOURS_DEFAULT

    hours = float(reclaim_home_config_value(home, 'safety', 'reclaim.delegate_abandonment_age_hours',
                                            RECLAIM_DELEGATE_ABANDONMENT_AGE_HOURS_DEFAULT))
    if hours <= 0:
        raise ValueError('delegate abandonment age must be positive')
    return hours


def reclaim_waiting_label(home, refs):
    """Name the waiting state with the applicable configured interval."""
    return f'owner lost; waiting for {reclaim_abandonment_hours(home, refs):g} h'


def reclaim_abandonment_age_reason(home, path, now, refs):
    """Return the configured abandonment explanation only for an entirely old tree."""
    hours = reclaim_abandonment_hours(home, refs)
    if reclaim_tree_under_age(path, now.timestamp() - hours * RECLAIM_SECONDS_PER_HOUR):
        return None
    return f'abandoned (older than {hours:g} hours)'


def reclaim_tree_under_age(path, cutoff):
    """Check every entry without following symlinks, including dangling links."""
    def raise_reclaim_age_walk_error(error):
        raise error

    info = path.lstat()
    if sqlite_file_times(info) is None:
        raise OSError(f'reclaim file times outside SQLite range: {path}')
    if info.st_mtime >= cutoff:
        return True
    if not path.is_dir() or path.is_symlink():
        return False
    for root, directories, files in reclaim_walk_entries(path, onerror=raise_reclaim_age_walk_error):
        for name in (*directories, *files):
            child = Path(root) / name
            info = child.lstat()
            if sqlite_file_times(info) is None:
                raise OSError(f'reclaim file times outside SQLite range: {child}')
            if info.st_mtime >= cutoff:
                return True
    return False


def reclaim_registered_worktree_cleanliness(path, refs):
    """Refuse unarchived local content or commits in a registered worktree."""
    _reclaim_git_output = refs._reclaim_git_output
    ReclaimReferenceRefusal = refs.ReclaimReferenceRefusal
    if _reclaim_git_output(path, "ls-files", "--others", "--exclude-standard", "-z") or _reclaim_git_output(
        path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z"
    ):
        raise ReclaimReferenceRefusal("registered worktree has untracked or ignored content")
    if _reclaim_git_output(path, "status", "--porcelain", "--untracked-files=all"):
        raise ReclaimReferenceRefusal("registered worktree has uncommitted work")
    if _reclaim_git_output(path, "rev-list", "HEAD", "--not", "--branches", "--tags", "--remotes"):
        raise ReclaimReferenceRefusal("registered worktree has unpatched commits")


def reclaim_worktree_retention_reference(metadata, sidecar, now, refs):
    """Enforce the recorded retention deadline and patch capture."""
    ReclaimReferenceUnknown = refs.ReclaimReferenceUnknown
    ReclaimReferenceRefusal = refs.ReclaimReferenceRefusal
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


def reclaim_delegate_abandonment(home, path, now, refs):
    """Describe an old lost-owner item after validating all its owners."""
    _reclaim_owner_locations = refs._reclaim_owner_locations
    classify_reclaim_delegate_location = refs.classify_reclaim_delegate_location
    database, journal = _reclaim_owner_locations(Path(home))
    location = classify_reclaim_delegate_location(home, path)
    if location == 'delegate_worktrees':
        from spendguard.manage.token_operations import DELEGATE_WORKTREE_METADATA_FILENAME
        lost = False
        for sidecar in journal.glob(f'*/{DELEGATE_WORKTREE_METADATA_FILENAME}'):
            metadata = json.loads(sidecar.read_text(encoding='utf-8'))
            if Path(metadata['path']).expanduser().resolve() == path.resolve():
                lost |= reclaim_abandoned_worktree_owner_reference(database, sidecar.parent, refs, candidate=(home, path), now=now)
    else:
        return None
    return reclaim_abandonment_age_reason(home, path, now, refs) if lost else None


def reclaim_scan_registration_check(path, home, policy, worktree_category, abandonment, refs):
    """Verify registered worktrees before accepting a scanned candidate."""
    RECLAIM_PENDING_PREFIX = refs.RECLAIM_PENDING_PREFIX
    classify_reclaim_delegate_location = refs.classify_reclaim_delegate_location
    if (not path.name.startswith(RECLAIM_PENDING_PREFIX)
            and classify_reclaim_delegate_location(home, path) == worktree_category):
        policy['_reclaim_journal'].verify_registration(path, allow_dirty=bool(abandonment))


def record_reclaim_scan_abandonment(path, home, policy, now, worktree_category, abandoned_items, refs):
    """Verify registration and record the abandonment reason when present."""
    abandonment = reclaim_delegate_abandonment(home, path, now, refs)
    reclaim_scan_registration_check(path, home, policy, worktree_category, abandonment, refs)
    if abandonment:
        abandoned_items.append({'path': str(path), 'reason': abandonment})
