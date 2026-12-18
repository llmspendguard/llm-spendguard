"""Inspect and remove journaled worktree registrations safely."""
import os
from pathlib import Path

class ReclaimRegistrationChanged(OSError):
    """The registration can no longer safely be removed."""

def reclaim_remove_registration(identity, original):
    """Remove only the journaled administrative directory through open handles."""
    from spendguard.platform.home_reclaim_handle_walk import (
        RECLAIM_HANDLE_OPERATIONS_AVAILABLE, RECLAIM_HANDLE_UNAVAILABLE, reclaim_check_handle_identity,
        reclaim_handle_entry,
    )
    if not RECLAIM_HANDLE_OPERATIONS_AVAILABLE:
        raise OSError(RECLAIM_HANDLE_UNAVAILABLE)
    admin = Path(identity['path'])
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent_fd = os.open(admin.parent, flags)
    try:
        try:
            admin_fd = os.open(admin.name, flags, dir_fd=parent_fd)
        except FileNotFoundError as error:
            raise ReclaimRegistrationChanged('registration no longer exists') from error
        try:
            info = os.fstat(admin_fd)
            expected = (identity['device'], identity['inode'], identity['birthtime'])
            try:
                reclaim_check_handle_identity(info, expected)
            except OSError as error:
                raise ReclaimRegistrationChanged(str(error)) from error
            pointer_fd = os.open('gitdir', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=admin_fd)
            with os.fdopen(pointer_fd, 'r') as pointer:
                if Path(pointer.read().strip()) != original / '.git':
                    raise ReclaimRegistrationChanged('registration pointer changed')
            try:
                original.lstat()
            except FileNotFoundError:
                pass
            else:
                raise ReclaimRegistrationChanged('original path exists')
            reclaim_handle_entry(parent_fd, admin.name, info.st_dev, True, [0], 0, expected)
        finally:
            os.close(admin_fd)
    finally:
        os.close(parent_fd)



def reclaim_registration_identity(path, primary):
    """Read and validate the linked worktree's administrative identity."""
    from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown
    try:
        marker = (path / '.git').read_text(encoding='utf-8').strip()
        prefix = 'gitdir: '
        if not marker.startswith(prefix):
            raise ValueError('invalid worktree pointer')
        admin = (path / marker[len(prefix):]).resolve(strict=True)
        root = (primary / '.git' / 'worktrees').resolve(strict=True)
        if admin.parent != root or Path((admin / 'gitdir').read_text().strip()) != path / '.git':
            raise ValueError('registration pointer mismatch')
        info = admin.stat()
        return {'path': str(admin), 'device': info.st_dev, 'inode': info.st_ino,
                'birthtime': getattr(info, 'st_birthtime', None)}
    except (OSError, ValueError) as error:
        raise ReclaimReferenceUnknown('could not evaluate: worktree registration unreadable') from error

