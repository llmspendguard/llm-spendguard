"""Recheck execution ownership after its directory has been detached."""
import json


def reclaim_scan_registration_check(path, home, policy, worktree_category, abandonment):
    """Verify registered worktrees before accepting a scanned candidate."""
    from spendguard.platform.home_reclaim_references import RECLAIM_PENDING_PREFIX, classify_reclaim_delegate_location
    if (not path.name.startswith(RECLAIM_PENDING_PREFIX)
            and classify_reclaim_delegate_location(home, path) == worktree_category):
        policy['_reclaim_journal'].verify_registration(path, allow_dirty=bool(abandonment))


def verify_detached_execution_ownership(home, original, pending, owner_locations, candidate, now):
    """Check the original database key and the detached execution state."""
    from spendguard.platform.home_reclaim_references import _reclaim_execution_reference
    database, _ = owner_locations(home)
    return _reclaim_execution_reference(database, pending, candidate=(home, candidate),
                                        now=now, owner_id=original.name)


def capture_reclaim_owner_ids(home, path, location):
    """Capture job-store keys while the candidate still has its original name."""
    from pathlib import Path
    from spendguard.manage.token_operations import DELEGATE_WORKTREE_METADATA_FILENAME
    from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown, _reclaim_owner_locations
    if location == 'delegate_executions':
        return (path.name,)
    if location != 'delegate_worktrees':
        return ()
    _, journal = _reclaim_owner_locations(home)
    owners = []
    for sidecar in journal.glob(f'*/{DELEGATE_WORKTREE_METADATA_FILENAME}'):
        metadata = json.loads(sidecar.read_text(encoding='utf-8'))
        if Path(metadata['path']).expanduser().resolve() == path.resolve():
            owners.append(sidecar.parent.name)
    if not owners:
        raise ReclaimReferenceUnknown('worktree owner record missing')
    return tuple(owners)


def verify_reclaim_captured_registration(pending, original, registration, allow_dirty=False):
    """Check the captured administrative directory and detached Git worktree."""
    from pathlib import Path
    from spendguard.platform.home_reclaim_references import (
        ReclaimReferenceRefusal, ReclaimReferenceUnknown, _reclaim_git_output,
    )
    if registration is None:
        if (pending / '.git').exists() or (pending / '.git').is_symlink():
            raise ReclaimReferenceUnknown('worktree registration missing')
        return
    admin = Path(registration['path'])
    info = admin.lstat()
    if (info.st_dev, info.st_ino, getattr(info, 'st_birthtime', None)) != (
            registration['device'], registration['inode'], registration['birthtime']):
        raise ReclaimReferenceUnknown('worktree registration identity changed')
    if (admin / 'gitdir').is_symlink() or (pending / '.git').is_symlink():
        raise ReclaimReferenceUnknown('worktree registration is a symlink')
    if Path((admin / 'gitdir').read_text().strip()) != original / '.git':
        raise ReclaimReferenceUnknown('worktree registration pointer changed')
    marker = (pending / '.git').read_text(encoding='utf-8').strip()
    if marker != 'gitdir: ' + str(admin):
        raise ReclaimReferenceUnknown('worktree registration marker changed')
    if (admin / 'locked').exists():
        raise ReclaimReferenceRefusal('registered worktree is locked')
    if not (allow_dirty and registration.get('reclaim_archive')):
        verify_reclaim_captured_cleanliness(pending, _reclaim_git_output, ReclaimReferenceRefusal)


def verify_reclaim_captured_cleanliness(pending, git_output, refusal_type):
    """Recheck the detached worktree for changes that have not been archived."""
    for args in (('ls-files', '--others', '--exclude-standard', '-z'),
                 ('ls-files', '--others', '--ignored', '--exclude-standard', '-z'),
                 ('status', '--porcelain', '--untracked-files=all'),
                 ('rev-list', 'HEAD', '--not', '--branches', '--tags', '--remotes')):
        if git_output(pending, *args):
            raise refusal_type('registered worktree has uncommitted, untracked, ignored or unpatched work')


def verify_reclaim_captured_owners(home, pending, original, evidence, registration, now):
    """Re-read owner state by captured keys, never by either candidate path."""
    from pathlib import Path
    from spendguard.manage.token_operations import DELEGATE_WORKTREE_METADATA_FILENAME
    from spendguard.platform.home_reclaim_references import (
        ReclaimReferenceUnknown, _reclaim_owner_locations,
    )
    database, journal = _reclaim_owner_locations(home)
    if evidence.owner_database_present and not database.is_file():
        raise ReclaimReferenceUnknown('delegate job store unavailable')
    if not evidence.owner_ids:
        raise ReclaimReferenceUnknown('captured owner identifiers missing')
    if evidence.location == 'delegate_executions':
        verify_detached_execution_ownership(home, Path(evidence.owner_ids[0]), pending, _reclaim_owner_locations, pending, now)
        return
    abandoned = False
    for owner_id in evidence.owner_ids:
        execution = journal / owner_id
        if execution.parent != journal or execution.name != owner_id:
            raise ReclaimReferenceUnknown('invalid captured owner identifier')
        sidecar = execution / DELEGATE_WORKTREE_METADATA_FILENAME
        metadata = json.loads(sidecar.read_text(encoding='utf-8'))
        if Path(metadata['path']).expanduser() != original:
            raise ReclaimReferenceUnknown('worktree owner record changed')
        lost = verify_detached_execution_ownership(home, Path(owner_id), execution, _reclaim_owner_locations, pending, now)
        abandoned |= lost
        if not lost:
            verify_reclaim_captured_retention(metadata, now)
    verify_reclaim_captured_registration(pending, original, registration, allow_dirty=abandoned)


def verify_reclaim_captured_retention(metadata, now):
    """Check the captured owner's retention deadline and patch state."""
    from datetime import datetime
    from spendguard.platform.home_reclaim_references import ReclaimReferenceRefusal, ReclaimReferenceUnknown
    deadline = metadata.get('reclaim_not_before')
    if metadata.get('retained') and not deadline:
        raise ReclaimReferenceUnknown('retained worktree has no deadline')
    if deadline:
        parsed = datetime.fromisoformat(deadline)
        if parsed.tzinfo is None:
            raise ReclaimReferenceUnknown('worktree deadline lacks timezone')
        if now < parsed:
            raise ReclaimReferenceRefusal('worktree retention deadline not reached')
    if metadata.get('retained') and metadata.get('patch') is None:
        raise ReclaimReferenceRefusal('worktree patch has not been captured')
