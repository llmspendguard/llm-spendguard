"""Pre-v9c pending restore audits must be recovered or reported as unreviewed."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-legacy-restore-audit-")
import json
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

from spendguard.platform import distribution, distribution_user_site


def guard_legacy_distribution_audit_is_not_ignored():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        quarantine = quarantine_root / 'user-site-legacy'
        quarantine.mkdir(parents=True)
        metadata = site / 'llm_spendguard-legacy.dist-info'
        metadata.mkdir()
        (metadata / 'METADATA').write_text('Name: llm-spendguard\n')
        (metadata / 'RECORD').write_text('')
        hook = site / 'usercustomize.py'
        hook.write_text('original hook')
        snapshot = distribution_user_site.snapshot_distribution_artifact_tree([metadata, hook], site)
        state = {'site': str(site), 'entries': [{'original': str(metadata), 'relative': metadata.name}],
                 'hook_exists': True, 'site_listing': sorted(path.name for path in site.iterdir()),
                 'snapshot': snapshot, 'snapshot_roots': [str(metadata)], 'restored': False}
        shutil.copy2(hook, quarantine / 'hook-snapshot')
        shutil.move(str(metadata), str(quarantine / metadata.name))
        hook.write_text('replacement hook')
        audit = quarantine / distribution_user_site.USER_SITE_AUDIT_FILENAME
        audit.write_text(json.dumps(state))
        with mock.patch.object(distribution, 'distribution_config_value', return_value=str(quarantine_root)), \
                mock.patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'), \
                mock.patch.object(distribution.fleet, 'registered_interpreters'), \
                mock.patch.object(distribution.fleet, 'running_consumers'), \
                mock.patch.object(distribution, 'resolve_distribution_target', side_effect=RuntimeError('stop')):
            check_result = distribution.distribute_fleet(check=True)
            assert str(audit) in check_result['summary']['unreviewed'], 'legacy pending audit silently ignored in check'
            assert not json.loads(audit.read_text())['restored'], 'check mutated the legacy audit'
            apply_result = distribution.distribute_fleet()
        restored = json.loads(audit.read_text())['restored']
        if restored:
            actual = distribution_user_site.snapshot_distribution_artifact_tree([metadata, hook], site)
            assert actual == snapshot, 'legacy audit marked restored without restoring the snapshot'
        else:
            assert str(audit) in apply_result['summary']['unreviewed'], 'legacy pending audit silently ignored in apply'
            assert apply_result['exit_code'] != 0, 'unreviewed legacy restore reported success'


if __name__ == '__main__':
    try:
        guard_legacy_distribution_audit_is_not_ignored()
    except Exception as exc:
        print(f'[FAIL] legacy audit resumed or unreviewed: {type(exc).__name__}: {exc}')
        sys.exit(1)
    print('[OK] legacy audit resumed or unreviewed')
