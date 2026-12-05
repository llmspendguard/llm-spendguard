"""Interrupted installs and restore conflicts cannot escape rollback verification."""
import json
import tempfile
from pathlib import Path
from unittest import mock

from spendguard.platform import distribution_user_site as user_site


def guard_distribution_restore_partial_owned_namespace():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        old = site / 'llm_spendguard-old.dist-info'
        old.mkdir()
        (old / 'METADATA').write_text('Name: llm-spendguard\n')
        (old / 'RECORD').write_text('')
        quarantine = user_site.quarantine_distribution_user_artifacts(site, [old], root / 'quarantine')
        old.mkdir()
        (old / 'partial').write_text('partial')
        package = site / 'spendguard'
        package.mkdir()
        (package / '__init__.py').write_text('conflict')
        for name in ('__editable__.llm_spendguard-new.pth', '__editable___llm_spendguard_new_finder.py'):
            (site / name).write_text('partial')
        user_site.restore_quarantined_distribution_user_artifacts(quarantine)
        assert sorted(path.name for path in site.iterdir()) == [old.name]
        state = json.loads((quarantine / user_site.USER_SITE_AUDIT_FILENAME).read_text())
        assert state['restored'] and len(state['restore_conflicts']) == 4
        assert all((quarantine / item['backup']).exists() for item in state['restore_conflicts'])


def guard_distribution_restore_extra_is_not_verified():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine = user_site.quarantine_distribution_user_artifacts(site, [], root / 'quarantine')
        actual = user_site.snapshot_distribution_artifact_tree
        def inject_extra(paths, target):
            (site / '__editable__.llm_spendguard-extra.pth').write_text('extra')
            return actual(user_site.distribution_user_owned_roots(site), target)
        with mock.patch.object(user_site, 'snapshot_distribution_artifact_tree', side_effect=inject_extra):
            try:
                user_site.restore_quarantined_distribution_user_artifacts(quarantine)
            except RuntimeError:
                pass
            else:
                raise AssertionError('extra owned file accepted')
        assert not json.loads((quarantine / user_site.USER_SITE_AUDIT_FILENAME).read_text())['restored']


if __name__ == '__main__':
    guard_distribution_restore_partial_owned_namespace()
    guard_distribution_restore_extra_is_not_verified()
    print('distribution user-site restore v9c: PASS')
