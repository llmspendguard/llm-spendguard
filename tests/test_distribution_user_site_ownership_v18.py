"""Restore publication and retention preserve unowned data across interruptions."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-user-site-ownership-v18-")
import hashlib
import json
import tempfile
from pathlib import Path
from unittest import mock

from spendguard.platform import distribution_user_site as user_site


def guard_distribution_restore_conflict_intent_survives_interruption():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine = root / 'quarantine'
        quarantine.mkdir()
        audit = quarantine / user_site.USER_SITE_AUDIT_FILENAME
        state = {'site': str(site)}
        target = site / 'target'
        target.write_bytes(b'first')
        publish = user_site.publish_distribution_restore_exclusive

        def interrupted_publish(source, destination):
            publish(source, destination)
            raise KeyboardInterrupt

        with mock.patch.object(user_site, 'publish_distribution_restore_exclusive', side_effect=interrupted_publish):
            try:
                user_site.quarantine_distribution_restore_conflict(target, quarantine, state, audit)
            except KeyboardInterrupt:
                pass
        target.write_bytes(b'second')
        user_site.quarantine_distribution_restore_conflict(target, quarantine, state, audit)
        persisted = json.loads(audit.read_text())
        assert [(quarantine / item['backup']).read_bytes() for item in persisted['restore_conflicts']] == [b'first', b'second']


def guard_distribution_restore_publication_rejects_foreign_destination():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        payload = root / 'payload'
        destination = root / 'destination'
        payload.write_bytes(b'ours')
        destination.write_bytes(b'foreign')
        try:
            user_site.publish_distribution_restore_exclusive(payload, destination)
        except RuntimeError as exc:
            assert 'conflict gap' in str(exc)
        else:
            raise AssertionError('foreign destination was overwritten')
        assert destination.read_bytes() == b'foreign'
        assert payload.read_bytes() == b'ours'


def guard_distribution_retention_rejects_foreign_staging():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        marker_root = root / 'owned-quarantine'
        user_site.verify_distribution_quarantine_root(marker_root, create=True)
        root = marker_root
        key = hashlib.sha256(str(site.resolve()).encode()).hexdigest()
        foreign = root / (user_site.USER_SITE_STAGING_PREFIX + key + '-foreign')
        foreign.mkdir()
        payload = foreign / 'data'
        payload.write_bytes(b'foreign')
        try:
            user_site.prune_distribution_user_site_backups(site, root, 1)
        except RuntimeError as exc:
            assert 'staging audit ownership gap' in str(exc)
        else:
            raise AssertionError('foreign staging was not reported')
        assert payload.read_bytes() == b'foreign'


if __name__ == '__main__':
    guard_distribution_restore_conflict_intent_survives_interruption()
    guard_distribution_restore_publication_rejects_foreign_destination()
    guard_distribution_retention_rejects_foreign_staging()
    print('distribution user-site ownership v18: PASS')
