"""Capture and verify the filesystem object detached for home reclamation."""
from dataclasses import dataclass
import os
from pathlib import Path
import stat
import tempfile

from spendguard.platform.home_reclaim_references import ReclaimReferenceRefusal, ReclaimReferenceUnknown
from spendguard.platform.home_reclaim_tree_traversal import reclaim_walk_entries
from spendguard.platform.platform_accessors import sqlite_file_times

RECLAIM_SECONDS_PER_DAY = 24 * 60 * 60


class ReclaimCandidateVanished(RuntimeError):
    """The original candidate disappeared before it was detached."""


def reclaim_original_lstat(path):
    """Identify a missing original only when its parent is still accessible."""
    from spendguard.platform.home_reclaim_references import RECLAIM_PENDING_PREFIX
    try:
        return path.lstat()
    except FileNotFoundError as error:
        if path.name.startswith(RECLAIM_PENDING_PREFIX):
            raise
        path.parent.stat()
        raise ReclaimCandidateVanished(str(path)) from error


@dataclass(frozen=True)
class ReclaimCaptureEvidence:
    device: int
    inode: int
    birthtime: float | None
    size: int | None
    mtime_ns: int | None
    category: str
    threshold: float | None
    location: str | None
    owner_ids: tuple
    snapshot_name: str | None
    captured_ns: int
    owner_database_present: bool | None
    filesystem_clock: bool = False


def capture_reclaim_eligibility(path, category, policy, now, home=None, abandonment=None):
    """Record the checked object's identity and applicable retention instant."""
    from spendguard.platform.home_reclaim_references import RECLAIM_PENDING_PREFIX
    if path.name.startswith(RECLAIM_PENDING_PREFIX):
        return None
    # Use the filesystem's own timestamp clock, which can lag CLOCK_REALTIME.
    # A same-tick descendant is ambiguous and is refused below.
    with tempfile.TemporaryFile(dir=path.parent) as clock_probe:
        captured_ns = os.fstat(clock_probe.fileno()).st_ctime_ns
    info = reclaim_original_lstat(path)
    if sqlite_file_times(info) is None:
        raise OSError(f'reclaim file times outside SQLite range: {path}')
    age_policy = policy['ephemeral'].get(category)
    threshold = (now.timestamp() - float(age_policy['max_age_days']) * RECLAIM_SECONDS_PER_DAY
                 if age_policy is not None else None)
    single = stat.S_ISREG(info.st_mode)
    location, owner_ids = None, ()
    owner_database_present = None
    if home is not None:
        from spendguard.platform.home_reclaim_references import classify_reclaim_delegate_location
        from spendguard.platform.home_reclaim_capture_ownership import capture_reclaim_owner_ids
        location = classify_reclaim_delegate_location(home, path)
        if abandonment:
            from spendguard.platform.home_reclaim_abandoned_delegate_jobs import RECLAIM_SECONDS_PER_HOUR
            from spendguard.platform.home_reclaim_references import reclaim_home_config_value
            from spendguard.platform.platform_accessors import RECLAIM_DELEGATE_ABANDONMENT_AGE_HOURS_DEFAULT
            hours = float(reclaim_home_config_value(home, 'safety', 'reclaim.delegate_abandonment_age_hours',
                                                    RECLAIM_DELEGATE_ABANDONMENT_AGE_HOURS_DEFAULT))
            threshold = now.timestamp() - hours * RECLAIM_SECONDS_PER_HOUR
        try:
            owner_ids = capture_reclaim_owner_ids(home, path, location)
            if location:
                from spendguard.platform.home_reclaim_references import _reclaim_owner_locations
                owner_database_present = _reclaim_owner_locations(home)[0].exists()
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ReclaimReferenceUnknown(f'could not evaluate: owner identifiers: {error}') from error
    return ReclaimCaptureEvidence(info.st_dev, info.st_ino, getattr(info, 'st_birthtime', None),
                                  info.st_size if single else None, info.st_mtime_ns if single else None,
                                  category, threshold, location, owner_ids,
                                  path.name if category == "state_snapshots" else None, captured_ns,
                                  owner_database_present, True)


def reclaim_capture_tree_changed(pending, evidence):
    """Read all descendants without following links; root ctime is changed by rename."""
    info = pending.lstat()
    if sqlite_file_times(info) is None:
        raise OSError(f'reclaim file times outside SQLite range: {pending}')
    if evidence.threshold is not None and info.st_mtime >= evidence.threshold:
        return True
    if evidence.size is not None and (info.st_size != evidence.size or info.st_mtime_ns != evidence.mtime_ns):
        return True
    if not stat.S_ISDIR(info.st_mode):
        return False
    def raise_capture_walk_error(error):
        raise error
    for root, directories, files in reclaim_walk_entries(pending, onerror=raise_capture_walk_error):
        for name in (*directories, *files):
            child = (Path(root) / name).lstat()
            if sqlite_file_times(child) is None:
                raise OSError(f'reclaim file times outside SQLite range: {Path(root) / name}')
            if ((evidence.threshold is not None and child.st_mtime >= evidence.threshold)
                    or child.st_ctime_ns >= evidence.captured_ns):
                return True
    return False


def verify_reclaim_capture(pending, original, evidence, home, policy, now, refusal_type, registration=None):
    """Return a refusal exception, or None only when detached evidence is safe."""
    from spendguard.platform.home_reclaim_allocation_ownership import (
        capture_reclaim_budgeted_open_paths, check_reclaim_open_paths, reclaim_worktree_retention_reason,
    )
    from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred
    from spendguard.platform.home_reclaim_mount_snapshot import capture_reclaim_mount_points, reclaim_check_mount_boundaries
    from spendguard.platform.home_reclaim_references import inspect_reclaim_candidate
    try:
        if not evidence.filesystem_clock:
            return ReclaimReferenceRefusal('capture lacks filesystem clock evidence')
        info = pending.lstat()
        if (info.st_dev, info.st_ino, getattr(info, 'st_birthtime', None)) != (
                evidence.device, evidence.inode, evidence.birthtime):
            return ReclaimReferenceRefusal('a different item was captured')
        if reclaim_capture_tree_changed(pending, evidence):
            return ReclaimReferenceRefusal('changed after the eligibility check')
        from spendguard.platform.home_reclaim_capture_ownership import verify_reclaim_captured_owners
        if evidence.location:
            verify_reclaim_captured_owners(home, pending, original, evidence, registration, now)
        elif evidence.category == 'state_snapshots':
            from spendguard.platform.home_reclaim_scan import reclaim_expired_state_snapshots
            expired = reclaim_expired_state_snapshots(home, policy['state_snapshots'], refusal_type,
                                                       pending, evidence.snapshot_name)
            if pending not in expired:
                return ReclaimReferenceRefusal('snapshot is now within the retention rank')
        else:
            inspect_reclaim_candidate(home, evidence.category, pending, now)
        reason = reclaim_worktree_retention_reason(pending, home, set())
        if reason:
            return ReclaimReferenceRefusal(reason)
        reclaim_check_mount_boundaries(pending, capture_reclaim_mount_points(), refusal_type)
        snapshot = capture_reclaim_budgeted_open_paths(policy['lsof_executable'], policy)
        check_reclaim_open_paths(pending, snapshot)
    except ReclaimTickDeferred as error:
        return error
    except ReclaimReferenceRefusal as error:
        return error
    except refusal_type as error:
        return ReclaimReferenceRefusal(str(error))
    except (OSError, ValueError, KeyError, TypeError, ReclaimReferenceUnknown) as error:
        return ReclaimReferenceUnknown(f'could not evaluate: {error}')
    return None


def verify_abandoned_reclaim_archive(record, home, unknown_type):
    """Verify both complete saved objects remain in the private archive."""
    from spendguard.platform.home_reclaim_abandoned_delegate_jobs import (
        RECLAIM_ARCHIVE_DIRECTORY, RECLAIM_ARCHIVE_TREE, RECLAIM_ARCHIVE_BUNDLE, reclaim_archive_digest,
    )
    try:
        directory = Path(record['directory'])
        root = home / RECLAIM_ARCHIVE_DIRECTORY
        if root.is_symlink() or directory.is_symlink() or directory.parent != root:
            raise ValueError('archive location changed')
        for name, key in ((RECLAIM_ARCHIVE_TREE, 'tree_sha256'), (RECLAIM_ARCHIVE_BUNDLE, 'bundle_sha256')):
            saved = directory / name
            if saved.is_symlink() or reclaim_archive_digest(saved) != record[key]:
                raise ValueError(f'archive verification failed: {name}')
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise unknown_type(f'could not evaluate worktree archive: {error}') from error
