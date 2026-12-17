"""Resolve absent pending paths in the reclaim intent journal."""
from pathlib import Path


def finish_reclaim_missing_entries(journal):
    """Keep blocked restores and registrations while removing completed intents."""
    from spendguard.platform.home_reclaim_allocation_ownership import reclaim_pending_path_missing
    from spendguard.platform.home_reclaim_references import RECLAIM_REGISTRATION_PENDING, RECLAIM_REMOVING, RECLAIM_RESTORE_BLOCKED
    missing = [entry for entry in journal.entries if entry.get('confirmed') is True and entry.get('state') != RECLAIM_RESTORE_BLOCKED
               and reclaim_pending_path_missing(Path(entry['pending'])) and not entry.get('registration')
               and not (entry.get('walk_cycle') and entry.get('state') == RECLAIM_REMOVING)]
    for entry in journal.entries:
        if (entry.get('confirmed') is True and entry.get('state') != RECLAIM_RESTORE_BLOCKED and entry.get('registration')
                and reclaim_pending_path_missing(Path(entry['pending']))
                and not (entry.get('walk_cycle') and entry.get('state') == RECLAIM_REMOVING)):
            entry['state'] = RECLAIM_REGISTRATION_PENDING
            journal.persist()
    if missing:
        journal.entries = [entry for entry in journal.entries if entry not in missing]
        journal.persist()
