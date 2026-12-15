"""Persist and enforce authorization for detached reclaim entries."""

from spendguard.platform.home_reclaim_references import ReclaimReferenceRefusal, ReclaimReferenceUnknown


def reclaim_confirm_detached(pending, original, journal, context):
    """Verify the recorded capture again, then durably authorize deletion."""
    from spendguard.platform.home_reclaim_capture_gate import ReclaimCaptureEvidence, verify_reclaim_capture
    from spendguard.platform.home_reclaim_restore import restore_refused_reclaim_capture

    entry = next(item for item in journal.entries if item['pending'] == str(pending))
    if entry.get('capture') is None:
        info = pending.lstat()
        if (info.st_dev, info.st_ino, getattr(info, 'st_birthtime', None)) != (
                entry['device'], entry['inode'], entry.get('birthtime')):
            raise ReclaimReferenceRefusal('pending removal changed since it was journaled')
        restore_refused_reclaim_capture(
            pending, journal, ReclaimReferenceRefusal('journaled before capture records existed; restored'))
    if entry.get('confirmed') is True:
        return
    try:
        capture = ReclaimCaptureEvidence(**entry['capture'])
        refusal = verify_reclaim_capture(pending, original, capture, *context, registration=entry.get("registration"))
    except (KeyError, TypeError, ValueError) as error:
        refusal = ReclaimReferenceUnknown(f'could not evaluate: missing capture record: {error}')
    if refusal is not None:
        restore_refused_reclaim_capture(pending, journal, refusal)
    entry['confirmed'] = True
    journal.persist()


def report_unfinished_reclaim_intents(journal, report):
    """Make every remaining intent visible when no earlier report names it."""
    reported = {item['path'] for item in (*report['refusals'], *report['failures'])}
    for entry in journal.entries:
        if entry['original'] not in reported and entry['pending'] not in reported:
            report['failures'].append({'path': entry['pending'], 'reason': 'journaled reclaim remains pending'})


def recover_unconfirmed_reclaim_entries(journal, context, apply, privacy_error):
    """Reverify every detached unconfirmed entry before ordinary selection."""
    from pathlib import Path
    from spendguard.platform.home_reclaim_references import (
        RECLAIM_REGISTRATION_PENDING, RECLAIM_RESTORE_BLOCKED, ReclaimReferenceRefusal,
    )
    protected, refusals, failures = set(), [], []
    for entry in list(journal.entries):
        if (entry.get('confirmed') is True and entry.get('capture') is not None) or entry.get('state') in (RECLAIM_RESTORE_BLOCKED, RECLAIM_REGISTRATION_PENDING):
            continue
        pending, original = Path(entry['pending']), Path(entry['original'])
        if not apply or not pending.exists():
            continue
        try:
            if privacy_error is not None:
                raise privacy_error
            reclaim_confirm_detached(pending, original, journal, context)
        except (ReclaimReferenceRefusal, ReclaimReferenceUnknown, OSError) as error:
            protected.update((pending, original))
            target = refusals if isinstance(error, ReclaimReferenceRefusal) else failures
            target.append({'path': str(pending), 'reason': str(error)})
    return protected, refusals, failures
