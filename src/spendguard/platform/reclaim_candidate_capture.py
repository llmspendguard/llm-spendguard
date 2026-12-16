"""Capture reclaim eligibility and preserve abandoned worktree content."""

import tarfile

from spendguard.platform.home_reclaim_abandoned_delegate_jobs import archive_abandoned_reclaim_worktree
from spendguard.platform.home_reclaim_allocation_ownership import reclaim_worktree_retention_reason
from spendguard.platform.home_reclaim_references import RECLAIM_PENDING_PREFIX, ReclaimReferenceUnknown

DELEGATE_WORKTREE_CATEGORY = "delegate_worktrees"
DELEGATE_EXECUTION_CATEGORY = "delegate_executions"


def reclaim_worktree_needs_archive(path):
    """Identify Git content whose only remaining copy may be this worktree."""
    from spendguard.platform.home_reclaim_references import _reclaim_git_output
    commands = (('ls-files', '--others', '--exclude-standard', '-z'),
                ('ls-files', '--others', '--ignored', '--exclude-standard', '-z'),
                ('status', '--porcelain', '--untracked-files=all'),
                ('rev-list', 'HEAD', '--not', '--remotes'))
    return any(_reclaim_git_output(path, *args) for args in commands)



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

