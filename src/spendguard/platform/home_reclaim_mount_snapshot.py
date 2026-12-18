"""Snapshot mount boundaries before inspecting reclaim candidates."""
import ctypes
from pathlib import Path
import re
import sys

from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown

RECLAIM_LINUX_MOUNTINFO = Path('/proc/self/mountinfo')
RECLAIM_MOUNT_ESCAPE = re.compile(rb'\\([0-7]{3})')
RECLAIM_MOUNT_POINT_FIELD = 4


def capture_reclaim_mount_points():
    """Read Linux mountinfo once; Darwin's native rename capability identifies it."""
    if hasattr(ctypes.CDLL(None), 'renamex_np'):
        return frozenset()
    if not sys.platform.startswith('linux'):
        return ReclaimReferenceUnknown('could not evaluate: mount table unavailable')
    try:
        rows = RECLAIM_LINUX_MOUNTINFO.read_bytes().splitlines()
        if not rows:
            raise ValueError('empty mount table')
        return frozenset(Path(re.sub(RECLAIM_MOUNT_ESCAPE, lambda match: bytes([int(match[1], 8)]),
                                    row.split()[RECLAIM_MOUNT_POINT_FIELD]).decode('utf-8', 'surrogateescape'))
                         for row in rows)
    except (OSError, ValueError, IndexError) as error:
        return ReclaimReferenceUnknown(f'could not evaluate mount table: {error}')


def reclaim_check_mount_boundaries(candidate, snapshot, refusal_type):
    if isinstance(snapshot, ReclaimReferenceUnknown):
        raise snapshot
    resolved = candidate.resolve()
    if any(mount == resolved or mount.is_relative_to(resolved) for mount in snapshot):
        raise refusal_type('contains another filesystem')
