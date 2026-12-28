"""Fail-closed reclamation of stale, regenerable spendguard-home artifacts.

Name adjudication: ``spendguard reclaim`` is a distinct home-files command, not a
command group.  Ledger freelist compaction remains the deliberately separate
``scripts/ops/ledger_reclaim.py`` operation and is cross-referenced by CLI help.

Selection here is parsing, not judgement: configured directory layout, ages and
filename grammars fully determine membership.  Reasonable reviewers cannot
disagree once those inputs are fixed, so an LLM would add cost and uncertainty.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
import time
from typing import Any

from spendguard.store.configuration import USE_LOG_FILENAME, active_spendguard_home

def __getattr__(name):
    """Keep historical exports available without loading reclaim machinery on startup."""
    if name == "RECLAIM_LSOF_RESERVE_SECONDS_DEFAULT":
        from spendguard.platform import home_reclaim_allocation_ownership
        return home_reclaim_allocation_ownership.RECLAIM_LSOF_RESERVE_SECONDS_DEFAULT
    if name == "reclaim_walk_entries":
        from spendguard.platform import home_reclaim_tree_traversal
        return home_reclaim_tree_traversal.reclaim_walk_entries
    if name in {"RECLAIM_LEDGER_RESTORE_POINTS_DIRECTORY", "HomeReclaimRefusal", "_assert_reclaim_path_safe"}:
        from spendguard.platform import home_reclaim_path_safety
        return getattr(home_reclaim_path_safety, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


RECLAIM_DEFAULT_EPHEMERAL_DIRECTORIES = {
    "delegate_executions": {"dirname": "delegate-executions", "max_age_days": 7, "enabled": True},
    "delegate_worktrees": {"dirname": "delegate-worktrees", "max_age_days": 2, "enabled": True},
    "legacy_overage_cache": {"dirname": ".", "max_age_days": 7, "enabled": True,
                             "file_pattern": r"^overage_events_cache\.json(?:\.corrupt\..+)?$"},
}
RECLAIM_DEFAULT_CACHE_DIRECTORIES = {
    "distribution_checkouts": {"dirname": "distribution-checkouts", "enabled": True},
    "distribution_wheels": {"dirname": "distribution-wheels", "enabled": True},
}
RECLAIM_DEFAULT_ROTATED_LOGS = {
    "enabled": False,
    "pattern": r"^lane_queue_archive\.jsonl\.[1-9][0-9]*$",
}
RECLAIM_DEFAULT_STATE_SNAPSHOTS = {
    "enabled": True,
    "pattern": r"^(?P<module>.+)_state\.(?P<stamp>[0-9]{8}T[0-9]{6}Z)\.(?:.+-state|save)\.json$",
    "timestamp_format": "%Y%m%dT%H%M%SZ",
    "keep_per_module": 1,
}
RECLAIM_DEFAULT_PROTECTION = {
    "exact_names": [
        "spend.db", "lane_queue.db", "delegate_jobs.db", "fleet.db",
        "capability_index.db", "gate_log.jsonl", "conv_index.json",
    ],
    "protected_directories": ["snapshots"],
    "live_state_pattern": rf"^(?:.+\.json~?|{re.escape(USE_LOG_FILENAME)}(?:\.lock|\.[1-9][0-9]*\.(?:gz|pending))?)$",
}
RECLAIM_LSOF_EXECUTABLE_DEFAULT = "lsof"
RECLAIM_FREE_SPACE_TOLERANCE_BYTES_DEFAULT = 0
RECLAIM_CAPABILITY_CATALOG_MAX_AGE_DAYS = 7
RECLAIM_EXIT_SUCCESS = 0
RECLAIM_EXIT_INCOMPLETE = 2
RECLAIM_SCHEDULED_STATE_BATCH = 32
RECLAIM_AUDIT_BUDGET_SECONDS = 20.0



def _reclaim_setting(key: str, default: Any, home: Path) -> Any:
    from spendguard.platform.home_reclaim_references import reclaim_home_config_value

    return reclaim_home_config_value(home, "safety", f"reclaim.{key}", default)


def _resolved_reclaim_policy(home: Path) -> dict[str, Any]:
    reserve_seconds = sys.modules[__name__].RECLAIM_LSOF_RESERVE_SECONDS_DEFAULT
    return {
        "ephemeral": _reclaim_setting("ephemeral", RECLAIM_DEFAULT_EPHEMERAL_DIRECTORIES, home),
        "caches": _reclaim_setting("caches", RECLAIM_DEFAULT_CACHE_DIRECTORIES, home),
        "rotated_logs": _reclaim_setting("rotated_logs", RECLAIM_DEFAULT_ROTATED_LOGS, home),
        "state_snapshots": _reclaim_setting("state_snapshots", RECLAIM_DEFAULT_STATE_SNAPSHOTS, home),
        "protection": _reclaim_setting("protection", RECLAIM_DEFAULT_PROTECTION, home),
        "lsof_executable": _reclaim_setting("lsof_executable", RECLAIM_LSOF_EXECUTABLE_DEFAULT, home),
        "lsof_reserve_seconds": _reclaim_setting("lsof_reserve_seconds", reserve_seconds, home),
        "free_space_tolerance_bytes": _reclaim_setting("free_space_tolerance_bytes", RECLAIM_FREE_SPACE_TOLERANCE_BYTES_DEFAULT, home),
    }


def _contained_tree_size(
    path: Path,
    home: Path,
    protection: dict[str, Any],
    *,
    allowed_live_state_pattern: str | None = None,
    protect_nested: bool = False,
) -> int:
    from spendguard.platform.home_reclaim_path_safety import HomeReclaimRefusal, _assert_reclaim_path_safe
    from spendguard.platform.home_reclaim_tree_traversal import reclaim_walk_entries

    _assert_reclaim_path_safe(
        path, home, protection, allowed_live_state_pattern=allowed_live_state_pattern,
    )
    from spendguard.platform.home_reclaim_allocation_ownership import RECLAIM_STAT_BLOCK_BYTES
    from spendguard.platform.home_reclaim_handle_walk import reclaim_handle_tree
    from spendguard.platform.home_reclaim_references import reclaim_cache_path_check

    _, error = reclaim_handle_tree(path, False, RECLAIM_STAT_BLOCK_BYTES)
    if error:
        if str(error) == "contains another filesystem":
            raise HomeReclaimRefusal(str(error))
        raise error

    if protect_nested:
        reclaim_cache_path_check(path, protection, HomeReclaimRefusal)
    if path.is_symlink() or path.is_file():
        return path.lstat().st_size
    total = path.lstat().st_size
    def raise_reclaim_walk_error(error: OSError) -> None:
        raise error

    for root, directories, files in reclaim_walk_entries(path, onerror=raise_reclaim_walk_error):
        root_path = Path(root)
        for name in (*directories, *files):
            child = root_path / name
            if protect_nested:
                _assert_reclaim_path_safe(child, home, protection)
                reclaim_cache_path_check(child, protection, HomeReclaimRefusal)
            total += child.lstat().st_size
    return total


def _lsof_owner_output(path: Path, executable: str) -> str:
    from spendguard.platform.home_reclaim_path_safety import HomeReclaimRefusal
    from spendguard.platform.home_reclaim_allocation_ownership import reclaim_lsof_owner_output
    return reclaim_lsof_owner_output(path, executable, HomeReclaimRefusal)


def _state_snapshot_candidates(home: Path, policy: dict[str, Any]) -> list[Path]:
    from spendguard.platform.home_reclaim_path_safety import HomeReclaimRefusal
    from spendguard.platform.home_reclaim_scan import reclaim_expired_state_snapshots

    return reclaim_expired_state_snapshots(home, policy, HomeReclaimRefusal)


def _selected_reclaim_units(home: Path, policy: dict[str, Any], now: datetime) -> dict[str, list[Path]]:
    selected: dict[str, list[Path]] = defaultdict(list)
    for category, declaration in policy["ephemeral"].items():
        if not declaration["enabled"]:
            continue
        parent = home / str(declaration["dirname"])
        if not parent.exists():
            continue
        pattern = declaration.get("file_pattern")
        selected[category].extend(child for child in parent.iterdir()
                                  if not child.is_symlink() and
                                  (child.is_file() and re.fullmatch(pattern, child.name)
                                   if pattern else child.is_dir()))
    for category, declaration in policy["caches"].items():
        if declaration["enabled"]:
            parent = home / str(declaration["dirname"])
            if parent.exists():
                selected[category].extend(parent.iterdir())
    selected["state_snapshots"].extend(_state_snapshot_candidates(home, policy["state_snapshots"]))
    return dict(selected)


def _check_reclaim_candidate(path: Path, category: str, home: Path, policy: dict[str, Any], now: datetime) -> int:
    from spendguard.platform.home_reclaim_path_safety import HomeReclaimRefusal
    from spendguard.platform.home_reclaim_references import (
        RECLAIM_PENDING_PREFIX,
        inspect_reclaim_candidate,
    )

    from spendguard.platform.home_reclaim_allocation_ownership import (
        check_reclaim_open_paths, check_reclaim_owner_and_age, reclaim_pending_block_state,
    )

    if policy.get("_reclaim_privacy_error") is not None:
        raise policy["_reclaim_privacy_error"]
    evidence = policy.get("_reclaim_manifest_evidence", {}).get(path)
    if not reclaim_pending_block_state(path, policy["_reclaim_journal"]):
        from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown
        if evidence is None or isinstance(policy["_reclaim_open_paths"], ReclaimReferenceUnknown):
            check_reclaim_open_paths(path, policy["_reclaim_open_paths"])
        elif evidence.open_refusal:
            from spendguard.platform.home_reclaim_references import ReclaimReferenceRefusal
            raise ReclaimReferenceRefusal(evidence.open_refusal)

    snapshot_pattern = (str(policy["state_snapshots"]["pattern"]) if category == "state_snapshots"
                        else policy["ephemeral"].get(category, {}).get("file_pattern"))
    size = (evidence.size if evidence is not None else
            _contained_tree_size(path, home, policy["protection"], allowed_live_state_pattern=snapshot_pattern,
                                 protect_nested=category in policy["caches"]))
    if path.name.startswith(RECLAIM_PENDING_PREFIX):
        policy["_reclaim_journal"].verify_pending(path)
        return size
    inspect_reclaim_candidate(home, category, path, now)
    if evidence is None:
        check_reclaim_owner_and_age(path, category, home, policy, now, HomeReclaimRefusal)
    else:
        check_reclaim_owner_and_age(path, category, home, policy, now, HomeReclaimRefusal, evidence=evidence)
    return size


def apply_reclaim_audit_maintenance(reclaim_home, configured_home, now, scheduled, *, deadline_at=None):
    """Move retained audit files, bounding scheduled work by elapsed time."""
    from spendguard.platform.home_reclaim_scan import compact_gate_audit_log, migrate_legacy_submission_audits
    from spendguard.store.configuration import LOG
    if not scheduled:
        compact_gate_audit_log(reclaim_home / LOG.name)
        moved = migrate_legacy_submission_audits(reclaim_home)
        from spendguard.interface import prune_cold_capability_catalogs
        prune_cold_capability_catalogs(
            configured_home, _reclaim_setting("capability_catalog_max_age_days", RECLAIM_CAPABILITY_CATALOG_MAX_AGE_DAYS, reclaim_home),
            now.timestamp())
        return moved, 0.0
    started = time.monotonic()
    total = 0
    audit_deadline = started + RECLAIM_AUDIT_BUDGET_SECONDS
    if deadline_at is not None:
        audit_deadline = min(audit_deadline, deadline_at)
    while time.monotonic() < audit_deadline:
        moved = migrate_legacy_submission_audits(reclaim_home)
        total += moved
        if moved == 0:
            break
    return total, time.monotonic() - started


def select_scheduled_state_generations(reclaim_home, policy):
    """Select only bounded redundant Claude Code state generations."""
    from spendguard.platform.home_reclaim_scan import RECLAIM_CLAUDECODE_STATE_MODULE
    snapshots = _state_snapshot_candidates(reclaim_home, policy["state_snapshots"])
    grammar = re.compile(str(policy["state_snapshots"]["pattern"]))
    return {"state_snapshots": [path for path in snapshots
            if (match := grammar.fullmatch(path.name)) is not None
            and match.group("module") == RECLAIM_CLAUDECODE_STATE_MODULE][:RECLAIM_SCHEDULED_STATE_BATCH]}


def reclaim_home_artifacts(
    *, apply: bool = False, home: str | None = None, now_utc: str | None = None,
    _scheduled: bool = False,
    _deadline_at: float | None = None,
) -> dict[str, Any]:
    """Select or delete configured stale home artifacts; dry-run is the default.

    ``now_utc`` is an ISO-8601 test/automation clock override. The report counts
    filesystem bytes selected and, on apply, bytes successfully removed.
    """
    from spendguard.platform.home_reclaim_path_safety import HomeReclaimLockContention, HomeReclaimRefusal

    reclaim_home = Path(home).expanduser() if home is not None else active_spendguard_home()
    configured_home = reclaim_home
    reclaim_home = reclaim_home.resolve(strict=True)
    now = datetime.fromisoformat(now_utc) if now_utc else datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise HomeReclaimRefusal("now_utc must include a timezone")
    from spendguard.platform.home_reclaim_allocation_ownership import capture_reclaim_budgeted_open_paths, verify_reclaim_private_roots
    from spendguard.platform.home_reclaim_intent_journal import ReclaimIntentJournal, reclaim_run_lock
    from spendguard.platform.home_reclaim_processing import process_reclaim_selection, select_reclaim_run_candidates
    from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred
    from spendguard.platform.home_reclaim_references import RECLAIM_REGISTRATION_PENDING, ReclaimReferenceUnknown

    with reclaim_run_lock(reclaim_home, HomeReclaimLockContention):
        audit_rows_moved = audit_duration = 0
        if apply:
            audit_rows_moved, audit_duration = apply_reclaim_audit_maintenance(
                reclaim_home, configured_home, now, _scheduled, deadline_at=_deadline_at)
        if _deadline_at is not None and time.monotonic() >= _deadline_at:
            return {"status": "deferred", "reason": "tick deadline", "audit_rows_moved": audit_rows_moved}
        policy = _resolved_reclaim_policy(reclaim_home)
        policy["_reclaim_deadline_at"] = _deadline_at
        from spendguard.platform.home_reclaim_mount_snapshot import capture_reclaim_mount_points
        policy['_reclaim_mount_points'] = capture_reclaim_mount_points()
        try:
            verify_reclaim_private_roots(reclaim_home)
        except (OSError, ReclaimReferenceUnknown) as error:
            policy["_reclaim_privacy_error"] = ReclaimReferenceUnknown(str(error))
        policy["_reclaim_journal"] = ReclaimIntentJournal(reclaim_home, now, HomeReclaimRefusal)
        policy["_reclaim_journal"].capture_gate_context = (reclaim_home, policy, now, HomeReclaimRefusal)
        missing_completions, missing_failures = [], []
        if apply and _scheduled and _deadline_at is None:
            from spendguard.platform.home_reclaim_walk_manifest import sweep_orphan_reclaim_walk_manifests
            sweep_orphan_reclaim_walk_manifests(reclaim_home, policy["_reclaim_journal"], lambda: None)
        if apply and _scheduled and _deadline_at is not None:
            from spendguard.platform.home_reclaim_manifest_removal import reclaim_recover_missing_manifest_roots
            try:
                missing_completions, missing_failures = reclaim_recover_missing_manifest_roots(
                    reclaim_home, policy["_reclaim_journal"], _deadline_at)
            except ReclaimTickDeferred:
                return {"status": "deferred", "reason": "tick deadline", "audit_rows_moved": audit_rows_moved}
        policy["_reclaim_journal"].finish_missing()
        from spendguard.platform.home_reclaim_exclusive_rename import reclaim_restore_blocked_entries
        protected, restore_failures, restored = reclaim_restore_blocked_entries(policy["_reclaim_journal"])
        pending_registrations = [entry for entry in policy["_reclaim_journal"].entries
                                 if entry.get("state") == RECLAIM_REGISTRATION_PENDING]
        from spendguard.platform.home_reclaim_confirmation import recover_unconfirmed_reclaim_entries
        try:
            recovered_protected, recovered_refusals, recovered_failures = recover_unconfirmed_reclaim_entries(
                policy["_reclaim_journal"], policy["_reclaim_journal"].capture_gate_context, apply, policy.get("_reclaim_privacy_error"))
        except ReclaimTickDeferred as error:
            return {"status": "deferred", "reason": str(error), "audit_rows_moved": audit_rows_moved,
                    "lsof_duration_seconds": policy.get("lsof_duration_seconds", 0.0)}
        protected.update(recovered_protected)
        selected = select_reclaim_run_candidates(
            reclaim_home, policy, now.astimezone(timezone.utc), _scheduled,
            select_scheduled_state_generations, _selected_reclaim_units)
        selected = {category: [path for path in paths if path not in protected]
                    for category, paths in selected.items()}
        policy["_reclaim_open_paths"] = set()
        if any(selected.values()):
            policy["_reclaim_open_roots"] = tuple({path.parent for paths in selected.values() for path in paths})
            try:
                policy["_reclaim_open_paths"] = capture_reclaim_budgeted_open_paths(policy["lsof_executable"], policy)
            except ReclaimTickDeferred as error:
                return {"status": "deferred", "reason": str(error), "audit_rows_moved": audit_rows_moved,
                        "lsof_duration_seconds": policy.get("lsof_duration_seconds", 0.0)}
        try:
            completed_manifests, manifest_refusals, manifest_failures = [], [], []
            if apply and _scheduled and _deadline_at is not None:
                from spendguard.platform.home_reclaim_manifest_removal import reclaim_resume_confirmed_manifests
                completed_manifests, manifest_refusals, manifest_failures = reclaim_resume_confirmed_manifests(
                    reclaim_home, policy, selected)
            report = process_reclaim_selection(reclaim_home, policy, now, selected, apply,
                                               _contained_tree_size, _check_reclaim_candidate, HomeReclaimRefusal)
        except ReclaimTickDeferred as error:
            reason = str(error) if str(error) == "open-files snapshot exceeded its allowance" else "tick deadline"
            return {"status": "deferred", "reason": reason, "audit_rows_moved": audit_rows_moved,
                    "lsof_duration_seconds": policy.get("lsof_duration_seconds", 0.0)}
        report["lsof_duration_seconds"] = policy.get("lsof_duration_seconds", 0.0)
        if _scheduled:
            for category, credited in (*missing_completions, *completed_manifests):
                report['categories'][category]['deleted'] += 1
                report['allocated_bytes_of_removed_files'] += credited
            report["audit_rows_moved"] = audit_rows_moved
            report["audit_rows_per_second"] = audit_rows_moved / audit_duration if audit_duration else 0.0
        report["refusals"].extend((*restored, *recovered_refusals, *manifest_refusals))
        report["failures"].extend((*restore_failures, *recovered_failures, *missing_failures, *manifest_failures))
        from spendguard.platform.home_reclaim_registration_recovery import reclaim_finish_pending_registrations
        reclaim_finish_pending_registrations(policy["_reclaim_journal"], pending_registrations, report, apply)
        from spendguard.platform.home_reclaim_references import RECLAIM_RESTORE_BLOCKED
        report["restore_blocked"] = sum(entry.get("state") == RECLAIM_RESTORE_BLOCKED
                                        for entry in policy["_reclaim_journal"].entries)
        from spendguard.platform.home_reclaim_confirmation import report_unfinished_reclaim_intents
        report_unfinished_reclaim_intents(policy["_reclaim_journal"], report)
        from spendguard.platform.home_reclaim_scan import report_reclaim_unreviewed_caches
        report_reclaim_unreviewed_caches(report, configured_home)
        if _deadline_at is not None:
            from spendguard.platform.home_reclaim_manifest_removal import reclaim_manifest_check_deadline
            from spendguard.platform.home_reclaim_walk_manifest import sweep_orphan_reclaim_walk_manifests
            try:
                sweep_orphan_reclaim_walk_manifests(
                    reclaim_home, policy["_reclaim_journal"], lambda: reclaim_manifest_check_deadline(_deadline_at))
            except ReclaimTickDeferred:
                report["status"] = "deferred"
                report["reason"] = "tick deadline"
        return report


def run_scheduled_home_reclaim(*, home=None, deadline_at=None):
    """Run the bounded reclaim-only work under the existing reclaim writer lock."""
    from spendguard.platform.home_reclaim_path_safety import HomeReclaimLockContention, HomeReclaimRefusal
    try:
        report = reclaim_home_artifacts(apply=True, home=str(home) if home is not None else None,
                                        _scheduled=True, _deadline_at=deadline_at)
    except HomeReclaimLockContention as error:
        return {"status": "deferred", "reason": str(error)}
    if report.get("status") == "deferred":
        return report
    if report["failures"] or report["refusals"] or report.get("restore_blocked"):
        raise HomeReclaimRefusal(f"scheduled reclaim incomplete: {report}")
    return {"audit_rows_moved": report["audit_rows_moved"],
            "audit_rows_per_second": report["audit_rows_per_second"],
            "lsof_duration_seconds": report["lsof_duration_seconds"],
            "state_generations_removed": report["categories"].get("state_snapshots", {}).get("deleted", 0)}


def run_home_reclaim_cli(
    *, apply: bool = False, json_output: bool = False, home: str | None = None, verbose: bool = False,
) -> int:
    """Render home reclamation; this does not run ledger VACUUM/recovery."""
    import json
    from spendguard.platform.home_reclaim_path_safety import HomeReclaimRefusal

    try:
        report = reclaim_home_artifacts(apply=apply, home=home)
    except (HomeReclaimRefusal, OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}) if json_output else f"REFUSED: {error}", file=sys.stderr)
        return RECLAIM_EXIT_INCOMPLETE
    from spendguard.platform.home_reclaim_cli_render import render_reclaim_cli_report
    render_reclaim_cli_report(report, apply, json_output, verbose)
    incomplete = (report["failures"] or report.get("restore_blocked", 0) or
                  any(item["could_not_evaluate"] for item in report["categories"].values()))
    return RECLAIM_EXIT_INCOMPLETE if apply and incomplete else RECLAIM_EXIT_SUCCESS
