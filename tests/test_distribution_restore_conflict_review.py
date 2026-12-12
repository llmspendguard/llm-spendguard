"""Operator review of restore conflicts preserves evidence and unblocks retention."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-restore-conflict-review-")
import hashlib
import json
import tempfile
from pathlib import Path

from spendguard.platform import distribution_user_site as user_site


def make_review_conflict(root, content=b'quarantined\n', live=b'live\n', *, tree=False):
    site = root / 'site'
    site.mkdir(exist_ok=True)
    quarantine_root = root / 'quarantine'
    backup = user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
    original = site / ('tree' if tree else 'item.txt')
    if tree:
        original.mkdir()
    else:
        original.write_bytes(content)
    audit = backup / user_site.USER_SITE_AUDIT_FILENAME
    state = json.loads(audit.read_text())
    user_site.quarantine_distribution_restore_conflict(original, backup, state, audit)
    if live is not None:
        if tree:
            original.mkdir()
        else:
            original.write_bytes(live)
    return quarantine_root, backup, original


def check_restore_conflict_listing():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        quarantine_root, backup, original = make_review_conflict(root, live=b'quarantined\n')
        entries = user_site.list_distribution_restore_conflicts(quarantine_root)
        assert len(entries) == 1
        entry = entries[0]
        assert entry['classification'] == 'identical' and entry['live_exists']
        assert Path(entry['original']) == original and Path(entry['moved']).read_bytes() == b'quarantined\n'
        assert entry['size'] == len(b'quarantined\n') and entry['mtime']
        original.write_bytes(b'changed\n')
        entry = user_site.list_distribution_restore_conflicts(quarantine_root)[0]
        assert entry['classification'] == 'differs' and '-changed' in entry['diff'] and '+quarantined' in entry['diff']
        original.unlink()
        assert user_site.list_distribution_restore_conflicts(quarantine_root)[0]['classification'] == 'live-missing'
        assert backup.exists()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        quarantine_root, _, _ = make_review_conflict(root, tree=True)
        assert user_site.list_distribution_restore_conflicts(quarantine_root)[0]['classification'] == 'empty-tree'
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
        assert user_site.list_distribution_restore_conflicts(quarantine_root) == []


def check_restore_conflict_resolution():
    for choice in ('keep-live', 'restore-quarantined'):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            quarantine_root, backup, original = make_review_conflict(root)
            entry = user_site.list_distribution_restore_conflicts(quarantine_root)[0]
            user_site.resolve_distribution_restore_conflict(entry['id'], choice, quarantine_root)
            assert original.read_bytes() == (b'live\n' if choice == 'keep-live' else b'quarantined\n')
            assert user_site.list_distribution_restore_conflicts(quarantine_root) == []
            state = json.loads((backup / user_site.USER_SITE_AUDIT_FILENAME).read_text())
            record = state['restore_conflict_resolutions'][-1]
            assert record['choice'] == choice and record['who'] and record['when']
            assert hashlib.sha256(b'live\n').hexdigest() in record.values()
            assert hashlib.sha256(b'quarantined\n').hexdigest() in record.values()
    with tempfile.TemporaryDirectory() as directory:
        quarantine_root, _, _ = make_review_conflict(Path(directory), live=None)
        entry = user_site.list_distribution_restore_conflicts(quarantine_root)[0]
        for identifier in (entry['id'], 'unknown'):
            try:
                user_site.resolve_distribution_restore_conflict(identifier, 'keep-live', quarantine_root)
            except (ValueError, RuntimeError, FileNotFoundError):
                pass
            else:
                raise AssertionError('missing live item or unknown conflict accepted')
        assert len(user_site.list_distribution_restore_conflicts(quarantine_root)) == 1


def check_restore_conflict_retention():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        quarantine_root, old, _ = make_review_conflict(root)
        user_site.commit_distribution_user_quarantine(old)
        newest = user_site.quarantine_distribution_user_artifacts(root / 'site', [], quarantine_root)
        user_site.commit_distribution_user_quarantine(newest)
        try:
            user_site.prune_committed_distribution_user_backups(newest, 1)
        except RuntimeError as error:
            assert 'spendguard release conflicts list' in str(error)
        else:
            raise AssertionError('unresolved conflict did not block retention')
        entry = user_site.list_distribution_restore_conflicts(quarantine_root)[0]
        user_site.resolve_distribution_restore_conflict(entry['id'], 'keep-live', quarantine_root)
        user_site.prune_committed_distribution_user_backups(newest, 1)
        assert not old.exists()


if __name__ == '__main__':
    for check in (check_restore_conflict_listing, check_restore_conflict_resolution, check_restore_conflict_retention):
        check()
        print(f'[OK] {check.__name__}')
