"""Editable record cleanup commits successful venv snapshots and rolls back failures."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-editable-refresh-quarantine-transaction-")
import json
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from spendguard.platform import distribution, distribution_user_site, fleet, setup

EDITABLE_TRANSACTION_PROJECT = 'llm-spendguard'
EDITABLE_TRANSACTION_VERSIONS = ('1.0.0', '1.0.1')
EDITABLE_TRANSACTION_BACKUP_RETENTION = 2


def editable_transaction_configuration(root, setting):
    if setting == distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING:
        return EDITABLE_TRANSACTION_BACKUP_RETENTION
    return str(root)


def editable_transaction_fixture(tmp_path):
    site = tmp_path / 'venv' / 'lib' / 'python' / 'site-packages'
    site.mkdir(parents=True)
    (tmp_path / 'pyproject.toml').write_text(f'[project]\nname = "{EDITABLE_TRANSACTION_PROJECT}"\n')
    records = []
    for version in EDITABLE_TRANSACTION_VERSIONS:
        record = site / f'llm_spendguard-{version}.dist-info'
        record.mkdir()
        (record / 'METADATA').write_text(f'Name: {EDITABLE_TRANSACTION_PROJECT}\nVersion: {version}\n')
        (record / 'RECORD').write_text(f'{record.name}/METADATA,,\n{record.name}/RECORD,,\n')
        records.append(record)
    return site, records


def test_editable_transaction_commits_venv_quarantine(tmp_path):
    site, records = editable_transaction_fixture(tmp_path)
    root = tmp_path / 'quarantine'
    probe = subprocess.CompletedProcess([], 0, json.dumps({'purelib': str(site), 'platlib': str(site)}), '')
    with mock.patch.object(setup._platform_accessors, 'resolve_distribution_config_value', side_effect=lambda setting: editable_transaction_configuration(root, setting)), \
         mock.patch.object(distribution, 'distribution_config_value', return_value=str(root)), \
         mock.patch.object(distribution_user_site, 'prune_distribution_user_site_backups') as prune:
        setup.verify_refreshed_editable_records('fixture-python', tmp_path, EDITABLE_TRANSACTION_VERSIONS[1],
                                               None, {}, execute=mock.Mock(return_value=probe))
        audits = list(root.glob(f'*/{distribution_user_site.USER_SITE_AUDIT_FILENAME}'))
        assert len(audits) == 1
        assert json.loads(audits[0].read_text())['state'] == 'committed'
        assert distribution.review_distribution_pending_restores(resume=True) == []
        assert not records[0].exists() and records[1].exists()
        prune.assert_called_once()


def test_editable_transaction_restores_failed_venv_verification(tmp_path):
    site, records = editable_transaction_fixture(tmp_path)
    root = tmp_path / 'quarantine'
    probe = subprocess.CompletedProcess([], 0, json.dumps({'purelib': str(site), 'platlib': str(site)}), '')
    original = distribution_user_site.recorded_distribution_user_artifacts
    calls = 0
    def transaction_broken_verification(*args):
        nonlocal calls
        calls += 1
        return original(*args) if calls == 1 else []
    with mock.patch.object(setup._platform_accessors, 'resolve_distribution_config_value', return_value=str(root)), \
         mock.patch.object(distribution_user_site, 'recorded_distribution_user_artifacts', side_effect=transaction_broken_verification):
        with pytest.raises(RuntimeError, match='editable install records'):
            setup.verify_refreshed_editable_records('fixture-python', tmp_path, EDITABLE_TRANSACTION_VERSIONS[1],
                                                   None, {}, execute=mock.Mock(return_value=probe))
    assert all(record.exists() for record in records)


def test_editable_transaction_prefers_purelib_duplicate(tmp_path):
    purelib, records = editable_transaction_fixture(tmp_path)
    platlib = tmp_path / 'venv' / 'platlib'
    platlib.mkdir()
    import shutil
    duplicate = platlib / records[1].name
    shutil.copytree(records[1], duplicate)
    root = tmp_path / 'quarantine'
    probe = subprocess.CompletedProcess([], 0, json.dumps({'purelib': str(purelib), 'platlib': str(platlib)}), '')
    with mock.patch.object(setup._platform_accessors, 'resolve_distribution_config_value', side_effect=lambda setting: editable_transaction_configuration(root, setting)), \
         mock.patch.object(distribution_user_site, 'prune_distribution_user_site_backups'):
        setup.verify_refreshed_editable_records('fixture-python', tmp_path, EDITABLE_TRANSACTION_VERSIONS[1],
                                               None, {}, execute=mock.Mock(return_value=probe))
    assert records[1].exists() and not records[0].exists() and not duplicate.exists()


def test_editable_transaction_restores_other_site_when_one_restore_fails(tmp_path):
    purelib, records = editable_transaction_fixture(tmp_path)
    platlib = tmp_path / 'venv' / 'platlib'
    platlib.mkdir()
    import shutil
    duplicate = platlib / records[0].name
    shutil.copytree(records[0], duplicate)
    root = tmp_path / 'quarantine'
    probe = subprocess.CompletedProcess([], 0, json.dumps({'purelib': str(purelib), 'platlib': str(platlib)}), '')
    original_records = distribution_user_site.recorded_distribution_user_artifacts
    original_restore = distribution_user_site.restore_quarantined_distribution_user_artifacts
    calls = 0
    restored = []
    def transaction_force_verification_failure(*args):
        nonlocal calls
        calls += 1
        return original_records(*args) if calls <= 2 else []
    def transaction_restore_one_failure(quarantine):
        restored.append(quarantine)
        if len(restored) == 1:
            raise OSError('injected restore failure')
        return original_restore(quarantine)
    with mock.patch.object(setup._platform_accessors, 'resolve_distribution_config_value', return_value=str(root)), \
         mock.patch.object(distribution_user_site, 'recorded_distribution_user_artifacts', side_effect=transaction_force_verification_failure), \
         mock.patch.object(distribution_user_site, 'restore_quarantined_distribution_user_artifacts', side_effect=transaction_restore_one_failure):
        with pytest.raises(RuntimeError, match='editable install records') as raised:
            setup.verify_refreshed_editable_records('fixture-python', tmp_path, EDITABLE_TRANSACTION_VERSIONS[1],
                                                   None, {}, execute=mock.Mock(return_value=probe))
    assert len(restored) == 2
    assert any('injected restore failure' in note for note in raised.value.__notes__)
    audits = [json.loads(audit.read_text()) for audit in root.glob(f'*/{distribution_user_site.USER_SITE_AUDIT_FILENAME}')]
    assert sum(audit['restored'] for audit in audits) == 1


def test_fleet_refresh_verifies_source_version(tmp_path):
    checkout_version = EDITABLE_TRANSACTION_VERSIONS[0]
    (tmp_path / 'pyproject.toml').write_text(
        '[tool.setuptools.dynamic]\nversion = {attr = "example.version.__version__"}\n'
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n')
    version_module = tmp_path / 'src' / 'example' / 'version.py'
    version_module.parent.mkdir(parents=True)
    version_module.write_text(f'__version__ = {checkout_version!r}\n')
    with mock.patch.object(setup, 'refresh_consumer_editable_package') as refresh:
        fleet._refresh_editable_install('fixture-python', tmp_path)
    assert refresh.call_args.kwargs['expected_version'] == checkout_version


def test_editable_partial_commit_reports_committed_and_pending_sites(tmp_path):
    purelib, records = editable_transaction_fixture(tmp_path)
    platlib = tmp_path / 'venv' / 'platlib'
    platlib.mkdir()
    import shutil
    shutil.copytree(records[0], platlib / records[0].name)
    root = tmp_path / 'quarantine'
    probe = subprocess.CompletedProcess([], 0, json.dumps({'purelib': str(purelib), 'platlib': str(platlib)}), '')
    original_commit = distribution_user_site.commit_distribution_user_quarantine
    committed = []
    def transaction_fail_second_commit(quarantine):
        if committed:
            raise OSError('injected commit failure')
        original_commit(quarantine)
        committed.append(quarantine)
    with mock.patch.object(setup._platform_accessors, 'resolve_distribution_config_value', return_value=str(root)), \
         mock.patch.object(distribution_user_site, 'commit_distribution_user_quarantine', side_effect=transaction_fail_second_commit):
        with pytest.raises(RuntimeError, match='PARTIAL-COMMIT') as raised:
            setup.verify_refreshed_editable_records('fixture-python', tmp_path, EDITABLE_TRANSACTION_VERSIONS[1],
                                                   None, {}, execute=mock.Mock(return_value=probe))
    assert str(purelib) in str(raised.value) and str(platlib) in str(raised.value)
    states = {json.loads(audit.read_text())['state'] for audit in root.glob(f'*/{distribution_user_site.USER_SITE_AUDIT_FILENAME}')}
    assert states == {'committed', 'pending'}


def test_quarantine_copy_failure_reports_leftover_audit(tmp_path):
    site, records = editable_transaction_fixture(tmp_path)
    root = tmp_path / 'quarantine'
    (site / 'usercustomize.py').write_text('# fixture hook\n')
    with mock.patch.object(distribution_user_site.shutil, 'copy2', side_effect=OSError('injected copy failure')):
        with pytest.raises(OSError, match='leftover audit') as raised:
            distribution_user_site.quarantine_distribution_user_artifacts(site, records, root)
    audit, = root.glob(f'*/{distribution_user_site.USER_SITE_AUDIT_FILENAME}')
    assert str(audit) in str(raised.value)
    assert 'snapshotting' in str(raised.value)
    assert json.loads(audit.read_text())['state'] == 'snapshotting'


if __name__ == '__main__':
    import tempfile
    for transaction_test in (test_editable_transaction_commits_venv_quarantine,
                             test_editable_transaction_restores_failed_venv_verification,
                             test_editable_transaction_prefers_purelib_duplicate,
                             test_editable_transaction_restores_other_site_when_one_restore_fails,
                             test_editable_partial_commit_reports_committed_and_pending_sites,
                             test_quarantine_copy_failure_reports_leftover_audit,
                             test_fleet_refresh_verifies_source_version):
        with tempfile.TemporaryDirectory() as directory:
            transaction_test(Path(directory))
