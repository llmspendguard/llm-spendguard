"""Handle-relative same-filesystem inspection and removal of reclaim candidates."""
import os
import stat
import time

from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown
from spendguard.platform.home_reclaim_tree_traversal import reclaim_walk_entries


RECLAIM_HANDLE_OPERATIONS_AVAILABLE = (
    all(operation in os.supports_dir_fd for operation in (os.open, os.stat, os.unlink, os.rmdir))
    and os.listdir in os.supports_fd
    and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")
)
RECLAIM_FOREIGN_FILESYSTEM = "contains another filesystem"
RECLAIM_HANDLE_UNAVAILABLE = "could not evaluate: safe removal unavailable on this platform"


class ReclaimTickDeferred(TimeoutError):
    """The current reclaim tick ran out of time."""


def reclaim_check_handle_identity(info, expected):
    if expected is not None and (info.st_dev, info.st_ino, getattr(info, 'st_birthtime', None)) != expected:
        raise OSError('registration identity changed')


def reclaim_handle_entry(parent_fd, name, device, remove, credit, block_bytes, expected=None, *, deadline_at=None):
    """Inspect and optionally remove an entry through its open parent."""
    if deadline_at is not None and time.monotonic() >= deadline_at:
        raise ReclaimTickDeferred('reclaim deferred: tick deadline')
    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    reclaim_check_handle_identity(info, expected)
    if info.st_dev != device:
        raise OSError(RECLAIM_FOREIGN_FILESYSTEM)
    if stat.S_ISDIR(info.st_mode):
        child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        try:
            opened = os.fstat(child_fd)
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise OSError("could not evaluate: directory changed during removal")
            for child in reclaim_walk_entries(child_fd, directory_handle=True):
                reclaim_handle_entry(child_fd, child, device, remove, credit, block_bytes, deadline_at=deadline_at)
        finally:
            os.close(child_fd)
        if remove:
            if deadline_at is not None and time.monotonic() >= deadline_at:
                raise ReclaimTickDeferred('reclaim deferred: tick deadline')
            current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise OSError("could not evaluate: directory changed during removal")
            if deadline_at is not None and time.monotonic() >= deadline_at:
                raise ReclaimTickDeferred('reclaim deferred: tick deadline')
            os.rmdir(name, dir_fd=parent_fd)
    elif remove:
        if deadline_at is not None and time.monotonic() >= deadline_at:
            raise ReclaimTickDeferred('reclaim deferred: tick deadline')
        os.unlink(name, dir_fd=parent_fd)
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            credit[0] += info.st_blocks * block_bytes


def reclaim_handle_tree(pending, remove, block_bytes, journal=None, *, deadline_at=None):
    """Walk only through directory handles, refusing cross-device entries."""
    if remove:
        from spendguard.platform.home_reclaim_records import reclaim_require_confirmation
        reclaim_require_confirmation(next((entry for entry in journal.entries if entry["pending"] == str(pending)), None) if journal is not None else None)
    if not RECLAIM_HANDLE_OPERATIONS_AVAILABLE:
        raise ReclaimReferenceUnknown(RECLAIM_HANDLE_UNAVAILABLE)
    parent_fd = os.open(pending.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    credit = [0]
    try:
        info = os.stat(pending.name, dir_fd=parent_fd, follow_symlinks=False)
        try:
            reclaim_handle_entry(parent_fd, pending.name, info.st_dev, remove, credit, block_bytes, deadline_at=deadline_at)
        except OSError as error:
            return credit[0], error
    finally:
        os.close(parent_fd)
    return credit[0], None
