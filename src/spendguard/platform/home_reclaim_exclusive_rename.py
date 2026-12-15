"""Atomic no-replace rename for returning detached data to its owner."""
import ctypes
import errno
import os

RECLAIM_AT_CURRENT_DIRECTORY = -100
RECLAIM_RENAME_NOREPLACE = 1
RECLAIM_RENAME_EXCLUSIVE = 4


def reclaim_rename_without_replacement(source, destination):
    """Use the available native exclusive rename; fail closed if absent."""
    library = ctypes.CDLL(None, use_errno=True)
    source_bytes, destination_bytes = os.fsencode(source), os.fsencode(destination)
    if hasattr(library, 'renamex_np'):
        result = library.renamex_np(source_bytes, destination_bytes, RECLAIM_RENAME_EXCLUSIVE)
    elif hasattr(library, 'renameat2'):
        result = library.renameat2(RECLAIM_AT_CURRENT_DIRECTORY, source_bytes,
                                   RECLAIM_AT_CURRENT_DIRECTORY, destination_bytes, RECLAIM_RENAME_NOREPLACE)
    else:
        raise OSError(errno.ENOTSUP, 'exclusive rename unavailable')
    if result:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), str(destination))


def reclaim_restore_blocked_entries(journal):
    """Retry all blocked restores and return locations protected for this run."""
    from pathlib import Path
    from spendguard.platform.home_reclaim_references import RECLAIM_RESTORE_BLOCKED

    protected, failures, restored = set(), [], []
    for entry in list(journal.entries):
        if entry.get('state') != RECLAIM_RESTORE_BLOCKED:
            continue
        original, pending = Path(entry['original']), Path(entry['pending'])
        protected.update((original, pending))
        try:
            reclaim_rename_without_replacement(pending, original)
        except OSError as error:
            failures.append({'path': str(original), 'reason': f'restore blocked: {original}; pending: {pending}: {error}'})
        else:
            journal.finish(pending)
            restored.append({'path': str(original), 'reason': 'restored after blocked restore'})
    return protected, failures, restored
