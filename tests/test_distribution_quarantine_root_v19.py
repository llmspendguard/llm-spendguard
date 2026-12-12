"""Retention only mutates quarantines anchored to a private owned root."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-quarantine-root-v19-")
import json
import tempfile
import time
import uuid
from pathlib import Path
from unittest import mock

from spendguard.platform import distribution_user_site as user_site
from spendguard import config


def exercise_quarantine_root_guard_v19(case):
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / 'home'
        home.mkdir()
        root = home / 'quarantine' if case == 'legacy' else Path(temporary) / 'quarantine'
        root.mkdir()
        site = home / 'site'
        site.mkdir()
        backup = root / 'backup'
        backup.mkdir()
        audit = backup / user_site.USER_SITE_AUDIT_FILENAME
        state = {'site': str(site), 'state': 'snapshotting'}
        with mock.patch.object(config, 'HOME', home):
            if case in ('mismatch', 'mode'):
                root_id = uuid.uuid4().hex
                marker = {'home': str(home), 'created_at': time.time(), 'root_id': root_id}
                (root / '.spendguard-quarantine-root.json').write_text(json.dumps(marker))
                state['root_id'] = 'foreign' if case == 'mismatch' else root_id
            audit.write_text(json.dumps(state))
            if case == 'mode':
                root.chmod(0o770)
            if case == 'legacy':
                user_site.prune_distribution_user_site_backups(site, root, 1)
                assert not backup.exists()
                assert (root / '.spendguard-quarantine-root.json').exists()
            else:
                before = audit.read_bytes()
                try:
                    user_site.prune_distribution_user_site_backups(site, root, 1)
                except RuntimeError as exc:
                    assert 'gap' in str(exc)
                else:
                    raise AssertionError(f'{case} root was accepted')
                assert audit.read_bytes() == before


if __name__ == '__main__':
    for scenario in ('missing', 'mismatch', 'mode', 'legacy'):
        exercise_quarantine_root_guard_v19(scenario)
    print('distribution quarantine root v19: PASS')
