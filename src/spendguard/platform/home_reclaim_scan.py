"""Scan and account for home reclamation candidates."""
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
import re

from spendguard.platform.home_reclaim_allocation_ownership import reclaim_refusal_detail

RECLAIM_CLAUDECODE_STATE_MODULE = "claudecode"
RECLAIM_CLAUDECODE_HISTORY_BATCH_SIZE = 32
def reclaim_ranked_state_history(home, module, snapshots, keep):
    """Keep the configured generations, or just the rotated Claude Code backup."""
    ordered = sorted(snapshots, key=lambda item: item[0], reverse=True)
    previous = home / f"{module}_state.json~"
    if module == RECLAIM_CLAUDECODE_STATE_MODULE and previous.is_file() and not previous.is_symlink():
        return [path for _stamp, path in ordered[:RECLAIM_CLAUDECODE_HISTORY_BATCH_SIZE]]
    return [path for _stamp, path in ordered[keep:]]


def reclaim_expired_state_snapshots(home, policy, refusal_type, pending=None, snapshot_name=None):
    """Find snapshots outside their configured retention rank."""
    if not policy["enabled"]:
        return []
    grammar = re.compile(str(policy["pattern"]))
    by_module: dict[str, list[tuple[datetime, Path]]] = defaultdict(list)
    for path in home.iterdir():
        if not path.is_file():
            continue
        match = grammar.fullmatch(snapshot_name if path == pending else path.name)
        if match is None:
            continue
        stamp = datetime.strptime(match.group("stamp"), str(policy["timestamp_format"])).replace(tzinfo=timezone.utc)
        by_module[match.group("module")].append((stamp, path))
    keep = int(policy["keep_per_module"])
    if keep < 0:
        raise refusal_type("state snapshot keep count must be non-negative")
    return [path for module, snapshots in by_module.items()
            for path in reclaim_ranked_state_history(home, module, snapshots, keep)]


def scan_reclaim_category_evidence(category, paths, reclaim_home, policy, now, _contained_tree_size,
                          _check_reclaim_candidate, HomeReclaimRefusal, worktree_category):
    """Scan one selected category and distinguish refusals from evaluation errors.

    Every candidate is sized before its eligibility is checked, so the report
    accounts for refused artifacts as well as those selected for removal.
    """
    from spendguard.platform import home_reclaim_references as reclaim_refs
    from spendguard.platform.home_reclaim_references import (
        ReclaimReferenceRefusal, ReclaimReferenceUnknown,
    )
    from spendguard.platform.home_reclaim_abandoned_delegate_jobs import record_reclaim_scan_abandonment
    refusals = []
    accepted: list[tuple[Path, int]] = []
    held_bytes = refused_bytes = could_not_evaluate = 0
    reasons: dict[str, int] = defaultdict(int)
    abandoned_items = []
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
            record_reclaim_scan_abandonment(path, reclaim_home, policy, now, worktree_category,
                                            abandoned_items, reclaim_refs)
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
        "compacted": 0, "compacted_bytes_before": 0, "compacted_bytes_after": 0,
        "items": [str(path) for path, _size in accepted],
        "held_bytes": held_bytes, "eligible_bytes": category_bytes,
        "refused_bytes": refused_bytes, "reasons": dict(reasons),
        "could_not_evaluate": could_not_evaluate,
        "abandoned": len(abandoned_items), "abandoned_items": abandoned_items,
    }

    return accepted, summary, refusals
