"""Process selected home reclamation units and remove detached artifacts.

Selection reports estimates; deletion credits allocated blocks only at unlink.
Each candidate is rechecked before it is detached and a partial failure leaves
its journal entry for the normal recovery checks.  Worktrees precede their
owning executions, whose metadata is needed until the worktrees are removed.
"""
import shutil
import tarfile
from pathlib import Path
from typing import Any

from spendguard.platform.home_reclaim_allocation_ownership import (
    reclaim_filter_retained_executions, reclaim_unlink_pending_tree,
    reclaim_worktree_retention_reason,
)
from spendguard.platform.home_reclaim_abandoned_delegate_jobs import archive_abandoned_reclaim_worktree
from spendguard.platform.home_reclaim_references import (
    RECLAIM_PENDING_PREFIX, RECLAIM_REGISTRATION_PENDING, ReclaimReferenceUnknown,
)

DELEGATE_WORKTREE_CATEGORY = "delegate_worktrees"
DELEGATE_EXECUTION_CATEGORY = "delegate_executions"


def select_reclaim_run_candidates(home, policy, now, scheduled, scheduled_selector, full_selector):
    """Select the scheduled batch or the full run, including recoverable pending units."""
    if scheduled:
        return scheduled_selector(home, policy)
    selected = full_selector(home, policy, now)
    for entry in policy["_reclaim_journal"].entries:
        category = entry.get("category")
        pending = Path(entry["pending"])
        if category in (*policy["ephemeral"], *policy["caches"], "state_snapshots"):
            units = selected.setdefault(category, [])
            if pending not in units and (pending.exists() or pending.is_symlink()):
                units.append(pending)
    return selected


def reclaim_worktree_needs_archive(path):
    """Identify Git content whose only remaining copy may be this worktree."""
    from spendguard.platform.home_reclaim_references import _reclaim_git_output
    commands = (('ls-files', '--others', '--exclude-standard', '-z'),
                ('ls-files', '--others', '--ignored', '--exclude-standard', '-z'),
                ('status', '--porcelain', '--untracked-files=all'),
                ('rev-list', 'HEAD', '--not', '--remotes'))
    return any(_reclaim_git_output(path, *args) for args in commands)


class ReclaimRegistrationRemovalError(RuntimeError):
    """Files were removed but their worktree registration could not be removed."""


def reclaim_detach_candidate(path, pending, category, journal):
    """Persist the intent and detach the original candidate."""
    if pending != path:
        if pending.exists() or pending.is_symlink():
            raise ReclaimReferenceUnknown(f"reclaim pending path already exists: {pending}")
        journal.record_reclaim_intent(path, pending, category)
        archive = getattr(journal, 'reclaim_archive', None)
        if archive is not None:
            entry = next(item for item in journal.entries if item['pending'] == str(pending))
            entry['archive'] = archive
            journal.persist()
        try:
            path.rename(pending)
        except FileNotFoundError:
            from spendguard.platform.home_reclaim_capture_gate import ReclaimCandidateVanished, reclaim_original_lstat
            try:
                reclaim_original_lstat(path)
            except ReclaimCandidateVanished:
                journal.finish(pending)
                raise
            raise
    else:
        journal.verify_pending(pending)


def delete_reclaim_candidate(category, path, journal, executable):
    """Atomically detach delegate directories before deleting their contents."""
    pending = path if path.name.startswith(RECLAIM_PENDING_PREFIX) else journal.pending_path(path)
    reclaim_detach_candidate(path, pending, category, journal)
    from spendguard.platform.home_reclaim_restore import enforce_reclaim_detached_gate
    entry = next(item for item in journal.entries if item["pending"] == str(pending))
    original = journal.original_path(pending)
    from spendguard.platform.home_reclaim_confirmation import reclaim_confirm_detached
    reclaim_confirm_detached(pending, original, journal, getattr(journal, "capture_gate_context", None))
    from spendguard.platform.home_reclaim_references import RECLAIM_REMOVING
    resuming = category == DELEGATE_EXECUTION_CATEGORY and entry.get('state') == RECLAIM_REMOVING
    if resuming:
        from spendguard.platform.home_reclaim_allocation_ownership import capture_reclaim_open_paths, check_reclaim_open_paths
        check_reclaim_open_paths(pending, capture_reclaim_open_paths(executable))
    else:
        enforce_reclaim_detached_gate(pending, original, journal, executable, None, None)
    entry = next(item for item in journal.entries if item['pending'] == str(pending))
    registration = entry.get('registration')
    if category == DELEGATE_WORKTREE_CATEGORY and registration is None and (pending / '.git').exists():
        raise ReclaimReferenceUnknown('could not evaluate: worktree registration unreadable')
    if category == DELEGATE_EXECUTION_CATEGORY:
        from spendguard.manage.token_operations import (
            delegate_record_archive_path, ensure_verified_delegate_record_archive,
        )
        archive = delegate_record_archive_path(original)
        if resuming and not archive.is_file():
            raise ReclaimReferenceUnknown('cannot resume execution removal without its verified archive')
        try:
            from spendguard.platform.home_reclaim_exclusive_rename import reclaim_rename_without_replacement
            ensure_verified_delegate_record_archive(pending, archive, allow_missing_source=resuming,
                                                    rename_without_replacement=reclaim_rename_without_replacement)
        except (ValueError, KeyError, EOFError, tarfile.TarError) as error:
            raise ReclaimReferenceUnknown(f'execution archive verification failed: {error}') from error
        if resuming:
            check_reclaim_open_paths(pending, capture_reclaim_open_paths(executable))
        else:
            from spendguard.platform.home_reclaim_capture_gate import ReclaimCaptureEvidence, verify_reclaim_capture
            from spendguard.platform.home_reclaim_restore import restore_refused_reclaim_capture
            evidence = ReclaimCaptureEvidence(**entry['capture'])
            refusal = verify_reclaim_capture(pending, original, evidence,
                                             *journal.capture_gate_context, registration=registration)
            if refusal is not None:
                restore_refused_reclaim_capture(pending, journal, refusal)
    journal.set_reclaim_state(pending, RECLAIM_REMOVING)
    credited, error = reclaim_unlink_pending_tree(pending, journal)
    if error:
        return credited, error, False
    return reclaim_finish_deleted_candidate(path, pending, journal, entry, registration, credited)


def reclaim_finish_deleted_candidate(path, pending, journal, entry, registration, credited):
    """Finish registration and journal cleanup after unlinking a candidate."""
    pruned = False
    if registration is not None:
        journal.set_reclaim_state(pending, RECLAIM_REGISTRATION_PENDING)
        reason, pruned = journal.resolve_pending_registration(entry)
        if reason:
            return credited, ReclaimRegistrationRemovalError(reason), False
    try:
        journal.finish(pending)
        reclaim_verify_removed_path(path)
    except OSError as error:
        return credited, error, pruned
    return credited, None, pruned


def reclaim_verify_removed_path(path):
    """Check the original location after removal."""
    if path.exists() or path.is_symlink():
        raise OSError("deletion returned but candidate remains")


def reclaim_scan_category(*args):
    from spendguard.platform.home_reclaim_scan import scan_reclaim_category_evidence
    return scan_reclaim_category_evidence(*args, DELEGATE_WORKTREE_CATEGORY)


def reclaim_record_apply_refusal(summary, refusals, path, size, error):
    """Account for an accepted candidate whose fresh evidence refused removal."""
    from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown
    summary['refused_bytes'] += size
    if isinstance(error, ReclaimReferenceUnknown):
        summary['could_not_evaluate'] += 1
    else:
        summary['reasons'][str(error)] = summary['reasons'].get(str(error), 0) + 1
    refusals.append({'path': str(path), 'reason': str(error)})



def reclaim_prepare_candidate_capture(path, category, home, policy, now, refusal_type, check):
    """Recheck eligibility and save any worktree content before detaching it."""
    from spendguard.platform import home_reclaim_references as reclaim_refs
    from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
    from spendguard.platform.home_reclaim_references import (
        classify_reclaim_delegate_location,
    )
    from spendguard.platform.home_reclaim_abandoned_delegate_jobs import reclaim_delegate_abandonment
    check(path, category, home, policy, now)
    abandonment = reclaim_delegate_abandonment(home, path, now, reclaim_refs)
    capture = capture_reclaim_eligibility(path, category, policy, now, home, abandonment)
    check(path, category, home, policy, now)
    reason = reclaim_worktree_retention_reason(path, home, set())
    if reason:
        raise refusal_type(reason)
    location = classify_reclaim_delegate_location(home, path)
    if location == DELEGATE_EXECUTION_CATEGORY and not path.name.startswith(RECLAIM_PENDING_PREFIX):
        from spendguard.manage.token_operations import delegate_record_archive_path, ensure_verified_delegate_record_archive
        from spendguard.platform.home_reclaim_exclusive_rename import reclaim_rename_without_replacement
        try:
            ensure_verified_delegate_record_archive(
                path, delegate_record_archive_path(path), rename_without_replacement=reclaim_rename_without_replacement)
        except (ValueError, KeyError, EOFError, tarfile.TarError) as error:
            raise ReclaimReferenceUnknown(f'execution archive verification failed: {error}') from error
    journal = policy['_reclaim_journal']
    journal.capture_evidence = capture
    journal.capture_gate_context = (home, policy, now, refusal_type)
    journal.reclaim_archive = None
    if (classify_reclaim_delegate_location(home, path) == DELEGATE_WORKTREE_CATEGORY
            and reclaim_delegate_abandonment(home, path, now, reclaim_refs) and reclaim_worktree_needs_archive(path)):
        journal.reclaim_archive = archive_abandoned_reclaim_worktree(path, home, reclaim_refs)


def reclaim_apply_selected_candidates(reclaim_home, policy, now, accepted_by_category, report_categories,
                                      refusals, failures, HomeReclaimRefusal, _check_reclaim_candidate,
                                      already_removed=None):
    """Remove accepted candidates independently while retaining partial credits."""
    from spendguard.platform.home_reclaim_references import (
        ReclaimReferenceRefusal, ReclaimReferenceUnknown, classify_reclaim_delegate_location,
    )
    from spendguard.platform.home_reclaim_capture_gate import ReclaimCandidateVanished
    freed_bytes = 0
    if already_removed is None:
        already_removed = []
    registrations_pruned = []
    # Worktree checks need the execution's owner record, so preserve it until
    # all worktree candidates have been checked and removed.
    candidates = [(category, path, size) for category, items in accepted_by_category.items()
                  for path, size in items]
    candidates.sort(key=lambda item: classify_reclaim_delegate_location(reclaim_home, item[1]) != DELEGATE_WORKTREE_CATEGORY)
    for category, path, size in candidates:
        try:
            reclaim_prepare_candidate_capture(path, category, reclaim_home, policy, now,
                                              HomeReclaimRefusal, _check_reclaim_candidate)
            original = (policy['_reclaim_journal'].original_path(path)
                        if path.name.startswith(RECLAIM_PENDING_PREFIX) else path)
            credited, error, pruned = delete_reclaim_candidate(
                classify_reclaim_delegate_location(reclaim_home, path) or category,
                path, policy['_reclaim_journal'], policy['lsof_executable'])
            freed_bytes += credited
            if error:
                if isinstance(error, ReclaimRegistrationRemovalError):
                    report_categories[category]["deleted"] += 1
                failures.append({"path": str(path), "reason": str(error)})
                continue
            if pruned:
                registrations_pruned.append(str(path))
            if classify_reclaim_delegate_location(reclaim_home, path) == DELEGATE_EXECUTION_CATEGORY:
                from spendguard.manage.token_operations import delegate_record_archive_path
                summary = report_categories[category]
                summary['compacted'] += 1
                summary['compacted_bytes_before'] += size
                summary['compacted_bytes_after'] += delegate_record_archive_path(original).stat().st_size
            else:
                report_categories[category]["deleted"] += 1
        except ReclaimCandidateVanished:
            already_removed.append({'path': str(path), 'reason': 'already removed by its owner'})
        except (ReclaimReferenceRefusal, ReclaimReferenceUnknown) as error:
            reclaim_record_apply_refusal(report_categories[category], refusals, path, size, error)
        except (HomeReclaimRefusal, OSError) as error:
            failures.append({"path": str(path), "reason": str(error)})

    return freed_bytes, registrations_pruned

def process_reclaim_selection(reclaim_home, policy, now, selected, apply,
                              _contained_tree_size, _check_reclaim_candidate, HomeReclaimRefusal):
    """Check all selections, then remove independent eligible artifacts.

    Worktrees precede their owner executions, whose sidecars remain necessary
    until their worktrees are removed. A failed deletion is recorded and does
    not prevent attempts on other eligible candidates.
    """
    report_categories: dict[str, dict[str, Any]] = {}
    accepted_by_category: dict[str, list[tuple[Path, int]]] = {}
    total_bytes = freed_bytes = 0
    refusals: list[dict[str, str]] = []
    from spendguard.platform.home_reclaim_references import classify_reclaim_delegate_location
    for category in (*policy["ephemeral"], *policy["caches"], "rotated_logs", "state_snapshots"):
        accepted, summary, category_refusals = reclaim_scan_category(
            category, selected.get(category, []), reclaim_home, policy, now,
            _contained_tree_size, _check_reclaim_candidate, HomeReclaimRefusal)
        accepted_by_category[category] = accepted
        report_categories[category] = summary
        total_bytes += summary["bytes"]
        refusals.extend(category_refusals)
    accepted_worktrees = {path.resolve() for category, items in accepted_by_category.items()
                          for path, _ in items if classify_reclaim_delegate_location(reclaim_home, path) == DELEGATE_WORKTREE_CATEGORY}
    retained_bytes, retained_refusals = reclaim_filter_retained_executions(
        accepted_by_category, report_categories, reclaim_home, accepted_worktrees)
    total_bytes += retained_bytes
    refusals.extend(retained_refusals)
    failures: list[dict[str, str]] = []
    already_removed: list[dict[str, str]] = []
    registrations_pruned = []
    free_before = shutil.disk_usage(reclaim_home).free
    if apply:
        freed_bytes, registrations_pruned = reclaim_apply_selected_candidates(
            reclaim_home, policy, now, accepted_by_category, report_categories,
            refusals, failures, HomeReclaimRefusal, _check_reclaim_candidate, already_removed)

    free_change = shutil.disk_usage(reclaim_home).free - free_before
    return ReclaimAllocationReport({
        "home": str(reclaim_home), "apply": apply, "categories": report_categories,
        "total_count": sum(item["count"] for item in report_categories.values()),
        "total_bytes": total_bytes, "allocated_bytes_of_removed_files": freed_bytes,
        "filesystem_free_space_change_bytes": free_change,
        "free_space_discrepancy": apply and abs(free_change - freed_bytes) > int(policy["free_space_tolerance_bytes"]),
        "refusals": refusals,
        "failures": failures, "already_removed": already_removed, "already_removed_count": len(already_removed),
        "registrations_pruned": registrations_pruned,
    })

class ReclaimAllocationReport(dict):
    """Expose the legacy lookup while serializing the accurate allocation label."""

    def __missing__(self, key):
        if key == "freed_bytes":
            return self["allocated_bytes_of_removed_files"]
        raise KeyError(key)


FULL_SNAPSHOT_VERIFY_SECONDS = 60.0
FULL_SNAPSHOT_PROGRESS_OPERATIONS = 1000
FULL_SNAPSHOT_REMOVALS_PER_TICK = 1


def retain_verified_full_snapshots(directory=None):
    """Prune one older copy only after a newer SQLite backup passes quick_check.

    The verification and directory walk share a deadline; an interrupted or corrupt
    backup raises, leaving every recovery point in place for the next tick.
    """
    import sqlite3
    import time

    from spendguard.store.configuration import home_dir

    directory = Path(directory) if directory is not None else home_dir() / "snapshots"
    if not directory.is_dir():
        return {"removed": 0}
    deadline = time.monotonic() + FULL_SNAPSHOT_VERIFY_SECONDS
    candidates = []
    for entry in directory.iterdir():
        if time.monotonic() >= deadline:
            raise TimeoutError("snapshot directory scan timed out")
        if entry.match("spend-*.db") and entry.is_file() and not entry.is_symlink():
            candidates.append(entry)
    candidates.sort(key=lambda path: (path.name.split("-", 2)[1], path.stat().st_mtime_ns), reverse=True)
    if len(candidates) < 2:
        return {"removed": 0}
    newest = candidates[0]
    before = newest.stat()
    with sqlite3.connect(newest.resolve().as_uri() + "?mode=ro", uri=True,
                         timeout=FULL_SNAPSHOT_VERIFY_SECONDS) as connection:
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline),
                                        FULL_SNAPSHOT_PROGRESS_OPERATIONS)
        schema = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='spend_events'"
        ).fetchone()
        if not schema or connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise sqlite3.DatabaseError("newest full snapshot failed verification")
    if newest.stat() != before:
        raise RuntimeError("newest full snapshot changed during verification")
    removed = 0
    for old in candidates[1:FULL_SNAPSHOT_REMOVALS_PER_TICK + 1]:
        if time.monotonic() >= deadline or newest.stat() != before:
            raise RuntimeError("snapshot verification expired or snapshot changed")
        old.unlink()
        for suffix in ("-wal", "-shm"):
            old.with_name(old.name + suffix).unlink(missing_ok=True)
        removed += 1
    return {"removed": removed, "remaining": len(candidates) - removed}
