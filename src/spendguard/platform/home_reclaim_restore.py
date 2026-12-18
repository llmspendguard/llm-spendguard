"""Restore a detached candidate refused by the post-rename gate."""


def restore_refused_reclaim_capture(pending, journal, refusal):
    """Restore exclusively, or preserve the durable intent for a retry."""
    from spendguard.platform.home_reclaim_exclusive_rename import reclaim_rename_without_replacement
    from spendguard.platform.home_reclaim_references import RECLAIM_RESTORE_BLOCKED, ReclaimReferenceUnknown
    original = journal.original_path(pending)
    try:
        reclaim_rename_without_replacement(pending, original)
    except OSError as error:
        journal.set_reclaim_state(pending, RECLAIM_RESTORE_BLOCKED)
        raise ReclaimReferenceUnknown(
            f'restore blocked: original path exists or rename failed: {original}; pending: {pending}: {error}'
        ) from error
    journal.finish(pending)
    raise refusal


def enforce_reclaim_detached_gate(pending, original, journal, executable, capture, context):
    """Require current evidence before unlinking a detached object."""
    if capture is None:
        from spendguard.platform.home_reclaim_allocation_ownership import reclaim_verify_detached_open_paths
        reclaim_verify_detached_open_paths(pending, journal, executable)
        return
    from spendguard.platform.home_reclaim_capture_gate import verify_reclaim_capture
    refusal = verify_reclaim_capture(pending, original, capture, *context)
    if refusal is not None:
        restore_refused_reclaim_capture(pending, journal, refusal)
