"""Interrupted installs and restore conflicts cannot escape rollback verification."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-user-site-restore-v9c-")
import json
import tempfile
from pathlib import Path
from unittest import mock

from spendguard.platform import distribution_user_site as user_site


def guard_distribution_restore_partial_owned_namespace(conflict):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        old = site / 'llm_spendguard-old.dist-info'
        old.mkdir()
        (old / 'METADATA').write_text('Name: llm-spendguard\n')
        (old / 'RECORD').write_text('')
        quarantine = user_site.quarantine_distribution_user_artifacts(site, [old], root / 'quarantine')
        if conflict == 'partial_metadata':
            old.mkdir()
            (old / 'partial').write_text('partial')
        elif conflict == 'unowned_package':
            package = site / 'spendguard'
            package.mkdir()
            (package / '__init__.py').write_text('conflict')
        else:
            (site / conflict).write_text('partial')
        user_site.restore_quarantined_distribution_user_artifacts(quarantine)
        assert sorted(path.name for path in site.iterdir()) == [old.name]
        state = json.loads((quarantine / user_site.USER_SITE_AUDIT_FILENAME).read_text())
        assert state['restored'] and len(state['restore_conflicts']) == 1
        assert all((quarantine / item['backup']).exists() for item in state['restore_conflicts'])


def guard_distribution_restore_extra_is_not_verified():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine = user_site.quarantine_distribution_user_artifacts(site, [], root / 'quarantine')
        actual = user_site.write_distribution_restore_audit
        def inject_extra(audit, state):
            actual(audit, state)
            if state.get('replacement_removed'):
                (site / '__editable__.llm_spendguard-extra.pth').write_text('extra')
        with mock.patch.object(user_site, 'write_distribution_restore_audit', side_effect=inject_extra):
            try:
                user_site.restore_quarantined_distribution_user_artifacts(quarantine)
            except RuntimeError:
                pass
            else:
                raise AssertionError('extra owned file accepted')
        assert not json.loads((quarantine / user_site.USER_SITE_AUDIT_FILENAME).read_text())['restored']


if __name__ == '__main__':
    failures = []
    cases = [(conflict, guard_distribution_restore_partial_owned_namespace, (conflict,))
             for conflict in ('partial_metadata', 'unowned_package', '__editable__.llm_spendguard-new.pth',
                              '__editable___llm_spendguard_new_finder.py')]
    cases.append(('extra_is_not_verified', guard_distribution_restore_extra_is_not_verified, ()))
    for name, guard, arguments in cases:
        try:
            guard(*arguments)
        except Exception as error:
            failures.append(name)
            print(f'[FAIL] {name}: {type(error).__name__}: {error}')
        else:
            print(f'[OK] {name}')
    raise SystemExit(bool(failures))
