"""Scan and account for home reclamation candidates."""
from collections import defaultdict
from pathlib import Path

from spendguard.platform.home_reclaim_allocation_ownership import reclaim_refusal_detail
from spendguard.platform.home_reclaim_references import RECLAIM_PENDING_PREFIX


def scan_reclaim_category_evidence(category, paths, reclaim_home, policy, now, _contained_tree_size,
                          _check_reclaim_candidate, HomeReclaimRefusal, worktree_category):
    """Scan one selected category and distinguish refusals from evaluation errors.

    Every candidate is sized before its eligibility is checked, so the report
    accounts for refused artifacts as well as those selected for removal.
    """
    from spendguard.platform.home_reclaim_references import (
        ReclaimReferenceRefusal, ReclaimReferenceUnknown, classify_reclaim_delegate_location,
    )
    refusals = []
    accepted: list[tuple[Path, int]] = []
    held_bytes = refused_bytes = could_not_evaluate = 0
    reasons: dict[str, int] = defaultdict(int)
    for path in paths:
        size = 0
        try:
            from spendguard.platform.home_reclaim_mount_snapshot import reclaim_check_mount_boundaries
            reclaim_check_mount_boundaries(path, policy['_reclaim_mount_points'], HomeReclaimRefusal)
            snapshot_pattern = str(policy["state_snapshots"]["pattern"]) if category == "state_snapshots" else None
            size = _contained_tree_size(path, reclaim_home, policy["protection"],
                                        allowed_live_state_pattern=snapshot_pattern,
                                        protect_nested=category in policy["caches"])
            held_bytes += size
            _check_reclaim_candidate(path, category, reclaim_home, policy, now)
            if (not path.name.startswith(RECLAIM_PENDING_PREFIX)
                    and classify_reclaim_delegate_location(reclaim_home, path) == worktree_category):
                policy['_reclaim_journal'].verify_registration(path)
            accepted.append((path, size))
        except (HomeReclaimRefusal, ReclaimReferenceRefusal, ReclaimReferenceUnknown, OSError) as error:
            detail = reclaim_refusal_detail(error)
            reason = detail.replace(str(path), "<candidate>")
            if isinstance(error, (OSError, ReclaimReferenceUnknown)):
                could_not_evaluate += 1
            else:
                reasons[reason] += 1
            refused_bytes += size
            refusals.append({"path": str(path), "reason": detail})
    category_bytes = sum(size for _path, size in accepted)
    summary = {
        "count": len(accepted), "bytes": category_bytes, "deleted": 0,
        "items": [str(path) for path, _size in accepted],
        "held_bytes": held_bytes, "eligible_bytes": category_bytes,
        "refused_bytes": refused_bytes, "reasons": dict(reasons),
        "could_not_evaluate": could_not_evaluate,
    }

    return accepted, summary, refusals


