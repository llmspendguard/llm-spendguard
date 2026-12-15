"""Capture and verify the filesystem object detached for home reclamation."""
from dataclasses import dataclass
import os
from pathlib import Path
import stat

from spendguard.platform.home_reclaim_references import ReclaimReferenceRefusal, ReclaimReferenceUnknown

RECLAIM_SECONDS_PER_DAY = 24 * 60 * 60


@dataclass(frozen=True)
class ReclaimCaptureEvidence:
    device: int
    inode: int
    birthtime: float | None
    size: int | None
    mtime_ns: int | None
    category: str
    threshold: float


def capture_reclaim_eligibility(path, category, policy, now):
    """Record the checked object's identity and applicable retention instant."""
    from spendguard.platform.home_reclaim_references import RECLAIM_PENDING_PREFIX
    if path.name.startswith(RECLAIM_PENDING_PREFIX):
        return None
    info = path.lstat()
    age_days = policy['ephemeral'].get(category, {}).get('max_age_days', 0)
    threshold = now.timestamp() - float(age_days) * RECLAIM_SECONDS_PER_DAY
    single = stat.S_ISREG(info.st_mode)
    return ReclaimCaptureEvidence(info.st_dev, info.st_ino, getattr(info, 'st_birthtime', None),
                                  info.st_size if single else None, info.st_mtime_ns if single else None,
                                  category, threshold)


def reclaim_capture_tree_changed(pending, evidence):
    """Read all descendants without following links; root ctime is changed by rename."""
    info = pending.lstat()
    if info.st_mtime > evidence.threshold:
        return True
    if evidence.size is not None and (info.st_size != evidence.size or info.st_mtime_ns != evidence.mtime_ns):
        return True
    if not stat.S_ISDIR(info.st_mode):
        return False
    def raise_capture_walk_error(error):
        raise error
    for root, directories, files in os.walk(pending, followlinks=False, onerror=raise_capture_walk_error):
        for name in (*directories, *files):
            child = (Path(root) / name).lstat()
            if child.st_mtime > evidence.threshold or child.st_ctime > evidence.threshold:
                return True
    return False


def verify_reclaim_capture(pending, original, evidence, home, policy, now, refusal_type):
    """Return a refusal exception, or None only when detached evidence is safe."""
    from spendguard.platform.home_reclaim_allocation_ownership import (
        capture_reclaim_open_paths, check_reclaim_open_paths, reclaim_worktree_retention_reason,
    )
    from spendguard.platform.home_reclaim_mount_snapshot import capture_reclaim_mount_points, reclaim_check_mount_boundaries
    from spendguard.platform.home_reclaim_references import classify_reclaim_delegate_location, inspect_reclaim_candidate
    try:
        info = pending.lstat()
        if (info.st_dev, info.st_ino, getattr(info, 'st_birthtime', None)) != (
                evidence.device, evidence.inode, evidence.birthtime):
            return ReclaimReferenceRefusal('a different item was captured')
        if reclaim_capture_tree_changed(pending, evidence):
            return ReclaimReferenceRefusal('changed after the eligibility check')
        location = classify_reclaim_delegate_location(home, original)
        if location == 'delegate_executions':
            from spendguard.platform.home_reclaim_references import _reclaim_owner_locations
            # The database keys the execution by its original name.
            from spendguard.platform.home_reclaim_capture_ownership import verify_detached_execution_ownership
            verify_detached_execution_ownership(home, original, pending, _reclaim_owner_locations)
        elif location == 'delegate_worktrees':
            return ReclaimReferenceUnknown('could not evaluate: detached worktree ownership')
        else:
            inspect_reclaim_candidate(home, evidence.category, pending, now)
        reason = reclaim_worktree_retention_reason(pending, home, set())
        if reason:
            return ReclaimReferenceRefusal(reason)
        reclaim_check_mount_boundaries(pending, capture_reclaim_mount_points(), refusal_type)
        check_reclaim_open_paths(pending, capture_reclaim_open_paths(policy['lsof_executable']))
    except ReclaimReferenceRefusal as error:
        return error
    except refusal_type as error:
        return ReclaimReferenceRefusal(str(error))
    except (OSError, ValueError, KeyError, TypeError, ReclaimReferenceUnknown) as error:
        return ReclaimReferenceUnknown(f'could not evaluate: {error}')
    return None
