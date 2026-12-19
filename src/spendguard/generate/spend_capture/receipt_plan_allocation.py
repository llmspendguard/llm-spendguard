"""Helpers extracted from the receipt reporting flow."""


def receipt_plan_values_with_gaps(project, gaps, tally_estimate, allocation_refused):
    """Read scoped and global plan values, preserving allocation failures and capture gaps."""
    from ...store.spend_search import LedgerReadError, LedgerReadTimeout
    from ...egress import receipt_error_display
    try:
        est_value = tally_estimate(repo=project) if project else tally_estimate()
        global_value = tally_estimate() if project else est_value
    except LedgerReadError as error:
        detail = (f"ledger read timed out after {error.budget:g}s: {receipt_error_display(error)}"
                  if isinstance(error, LedgerReadTimeout) else f"ledger read unavailable: {receipt_error_display(error)}")
        if project:
            raise allocation_refused(detail) from error
        gaps.append(detail)
        return None, None
    if est_value:
        gaps.extend(f"{source}: no writer, last stamped {date}"
                    for source, date in est_value.get("no_writer", {}).items())
    return est_value, global_value
