"""Restore must preserve user-owned paths resembling legacy staging names."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-restore-exclusive-temporaries-")
import json
import tempfile
from pathlib import Path

from spendguard.platform import distribution_user_site


RESTORE_SUFFIX = '.spendguard-restore'
RESTORE_TEMP_PREFIX = '.spendguard-restore-'


def guard_distribution_restore_legacy_staging_collision(kind):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        artifact = site / 'artifact'
        artifact.write_bytes(b'original artifact')
        quarantine = distribution_user_site.quarantine_distribution_user_artifacts(site, [artifact], root / 'quarantine')
        legacy = artifact.with_name(artifact.name + RESTORE_SUFFIX)
        if kind == 'directory':
            legacy.mkdir()
            payload = legacy / 'payload'
        else:
            payload = legacy
        payload.write_bytes(b'unrelated user data')
        try:
            distribution_user_site.restore_quarantined_distribution_user_artifacts(quarantine)
        except RuntimeError as error:
            assert str(legacy) in str(error), error
        assert payload.read_bytes() == b'unrelated user data'
        assert (legacy.is_dir() if kind == 'directory' else legacy.is_file())


def guard_distribution_restore_legacy_hook_staging_collision():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        hook = site / 'usercustomize.py'
        hook.write_bytes(b'original hook')
        quarantine = distribution_user_site.quarantine_distribution_user_artifacts(site, [], root / 'quarantine')
        hook.write_bytes(b'replacement hook')
        legacy = hook.with_name(hook.name + RESTORE_SUFFIX)
        legacy.write_bytes(b'unrelated user data')
        try:
            distribution_user_site.restore_quarantined_distribution_user_artifacts(quarantine)
        except RuntimeError as error:
            assert str(legacy) in str(error), error
        assert legacy.read_bytes() == b'unrelated user data'


def guard_distribution_restore_audited_temporary_identity(mode):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        artifact = site / 'artifact'
        artifact.write_bytes(b'original')
        quarantine = distribution_user_site.quarantine_distribution_user_artifacts(site, [artifact], root / 'quarantine')
        leftover = site / (RESTORE_TEMP_PREFIX + 'prior-attempt')
        leftover.mkdir()
        payload = leftover / 'payload'
        payload.write_bytes(b'leftover')
        audit = quarantine / distribution_user_site.USER_SITE_AUDIT_FILENAME
        state = json.loads(audit.read_text())
        def identity(path):
            stat = path.lstat()
            return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mode]
        if mode != 'unrecorded':
            state['restore_temporaries'] = [{'path': str(leftover), 'identity': {
                '.': identity(leftover), 'payload': identity(payload)}}]
            audit.write_text(json.dumps(state))
        if mode == 'changed':
            payload.write_bytes(b'changed identity size')
        try:
            distribution_user_site.restore_quarantined_distribution_user_artifacts(quarantine)
        except RuntimeError as error:
            assert mode != 'matching' and str(leftover) in str(error), error
        else:
            assert mode == 'matching', 'unproven temporary was not reported'
        if mode == 'matching':
            assert not leftover.exists()
            assert artifact.read_bytes() == b'original'
        else:
            assert payload.read_bytes() == (b'changed identity size' if mode == 'changed' else b'leftover')
            assert not artifact.exists(), 'restore mutated site before reporting gap'


if __name__ == '__main__':
    failures = []
    cases = [(f'artifact_{kind}', guard_distribution_restore_legacy_staging_collision, (kind,))
             for kind in ('file', 'directory')]
    cases.append(('hook_file', guard_distribution_restore_legacy_hook_staging_collision, ()))
    cases.extend((f'prior_{mode}', guard_distribution_restore_audited_temporary_identity, (mode,))
                 for mode in ('matching', 'changed', 'unrecorded'))
    for name, guard, arguments in cases:
        try:
            guard(*arguments)
        except Exception as error:
            failures.append(name)
            print(f'[FAIL] {name}: {type(error).__name__}: {error}')
        else:
            print(f'[OK] {name}')
    raise SystemExit(bool(failures))
