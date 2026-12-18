"""Scan and account for home reclamation candidates."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import time

from spendguard.platform.home_reclaim_allocation_ownership import reclaim_refusal_detail
from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred

RECLAIM_CAPABILITY_SQLITE_SUFFIX = '.sqlite3'
RECLAIM_CLAUDECODE_STATE_MODULE = "claudecode"
RECLAIM_CLAUDECODE_HISTORY_BATCH_SIZE = 32


def report_reclaim_unreviewed_caches(report, home):
    """Account for cache locations outside the selected home's authority."""
    from spendguard.store.configuration import reclaim_owned_capability_catalog_directory
    report['unreviewed'] = scan_reclaim_unreviewed_caches(home)
    if reclaim_owned_capability_catalog_directory(home) is None:
        report['unreviewed_reasons'] = {'capability_catalog': 'outside_reclaimed_home_or_symlink'}


def scan_reclaim_unreviewed_caches(home):
    """Count cache entries whose consumers cannot be proven from deployment records."""
    from spendguard.platform.distribution_user_site import USER_SITE_RUNTIME_SETTING
    from spendguard.platform.home_reclaim_references import reclaim_home_config_value
    from spendguard.store.configuration import (
        CONFIG_JSON, sections,
    )
    from spendguard.store.configuration import reclaim_owned_capability_catalog_directory

    declaration = next(item for item in sections()['distribute'] if item['key'] == USER_SITE_RUNTIME_SETTING)
    runtime_default = home / Path(declaration['default']).relative_to(CONFIG_JSON.parent)
    runtime_root = Path(reclaim_home_config_value(home, 'distribute', USER_SITE_RUNTIME_SETTING,
                                                  runtime_default)).expanduser()
    catalog_root = reclaim_owned_capability_catalog_directory(home)
    roots = {'capability_catalog': catalog_root, 'user_runtimes': runtime_root}
    counts = {}
    for label, root in roots.items():
        if root is None:
            counts[label] = None
            continue
        try:
            root.lstat()
        except FileNotFoundError:
            counts[label] = 0
            continue
        except OSError:
            counts[label] = None
            continue
        try:
            if root.is_symlink() or not root.is_dir():
                counts[label] = None
            elif label == 'capability_catalog':
                counts[label] = sum(1 for path in root.iterdir() if path.suffix == RECLAIM_CAPABILITY_SQLITE_SUFFIX)
            else:
                counts[label] = sum(1 if version.is_symlink() or not version.is_dir()
                                    else sum(1 for _ in version.iterdir()) for version in root.iterdir())
        except OSError:
            counts[label] = None
    return counts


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


def scan_reclaim_manifest_candidate(path, category, home, policy, now, snapshot_pattern, refusal_type):
    """Resume directory discovery and bounded evidence without losing a deferred cycle."""
    from spendguard.platform.home_reclaim_path_safety import _assert_reclaim_path_safe
    from spendguard.platform.home_reclaim_manifest_evidence import reclaim_manifest_evidence
    from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown
    from spendguard.platform.home_reclaim_walk_manifest import ReclaimWalkManifest

    deadline = policy['_reclaim_deadline_at']
    _assert_reclaim_path_safe(path, home, policy['protection'], allowed_live_state_pattern=snapshot_pattern)
    try:
        cycle = ReclaimWalkManifest.find_for_root(home, path)
        manifest = (ReclaimWalkManifest.resume(home, cycle, root=path) if cycle
                    else ReclaimWalkManifest.start(home, path))
    except ValueError as error:
        raise ReclaimReferenceUnknown(f'reclaim manifest unavailable: {error}') from error
    try:
        while not manifest.discovery_complete():
            if time.monotonic() >= deadline:
                raise ReclaimTickDeferred('reclaim discovery deferred: tick deadline')
            try:
                manifest.list_next_directory()
            except OSError as error:
                if str(error) == 'contains another filesystem':
                    raise refusal_type(str(error)) from error
                raise
            if time.monotonic() >= deadline:
                raise ReclaimTickDeferred('reclaim discovery deferred: tick deadline')
        declaration = policy['ephemeral'].get(category)
        cutoff = ((now - timedelta(days=float(declaration['max_age_days']))).timestamp()
                  if declaration else now.timestamp())
        snapshot = policy['_reclaim_open_paths']
        if isinstance(snapshot, ReclaimReferenceUnknown):
            snapshot = set()
        evidence = reclaim_manifest_evidence(manifest, home, policy['protection'],
                                             category in policy['caches'], cutoff, snapshot, deadline)
        if evidence.foreign_device:
            raise refusal_type('contains another filesystem')
        if evidence.symlink_refusal:
            raise OSError(evidence.symlink_refusal)
        if evidence.path_refusal:
            raise refusal_type(evidence.path_refusal)
        policy.setdefault('_reclaim_manifest_evidence', {})[path] = evidence
        return evidence.size
    finally:
        manifest.close_reclaim_walk_manifest()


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
            snapshot_pattern = (str(policy["state_snapshots"]["pattern"]) if category == "state_snapshots"
                                else policy["ephemeral"].get(category, {}).get("file_pattern"))
            if policy.get('_reclaim_deadline_at') is not None and path.is_dir() and not path.is_symlink():
                size = scan_reclaim_manifest_candidate(path, category, reclaim_home, policy, now,
                                                       snapshot_pattern, HomeReclaimRefusal)
            else:
                size = _contained_tree_size(path, reclaim_home, policy["protection"],
                                            allowed_live_state_pattern=snapshot_pattern,
                                            protect_nested=category in policy["caches"])
            held_bytes += size
            _check_reclaim_candidate(path, category, reclaim_home, policy, now)
            record_reclaim_scan_abandonment(path, reclaim_home, policy, now, worktree_category,
                                            abandoned_items, reclaim_refs)
            accepted.append((path, size))
        except ReclaimTickDeferred:
            raise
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


from spendguard.platform.gate_audit_segment_index import (
    compact_gate_audit_log as compact_gate_audit_log,
    gate_audit_lock as gate_audit_lock,
    maintain_gate_audit_index_batch as maintain_gate_audit_index_batch,
    read_gate_audit_records as read_gate_audit_records,
)


from spendguard.platform.submission_audit_catalog import (
    GATE_AUDIT_MIGRATION_BATCH as GATE_AUDIT_MIGRATION_BATCH,
    lookup_moved_submission_audits as lookup_moved_submission_audits,
    migrate_legacy_submission_audits as migrate_legacy_submission_audits,
    publish_indexed_submission_audit as publish_indexed_submission_audit,
)
