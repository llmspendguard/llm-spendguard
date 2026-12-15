"""Finish or report interrupted worktree registration cleanup."""

def reclaim_finish_pending_registrations(journal, entries, report, apply):
    """Complete or report administrative cleanup left by earlier runs."""
    for entry in entries:
        original = entry["original"]
        if apply:
            from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown
            try:
                reason, pruned = journal.resolve_pending_registration(entry)
            except ReclaimReferenceUnknown as error:
                reason, pruned = str(error), False
            if pruned:
                report["registrations_pruned"].append(original)
            else:
                report["failures"].append({"path": original, "reason": reason})
        else:
            report["failures"].append({"path": original, "reason": "registration cleanup pending"})
