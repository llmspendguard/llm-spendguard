"""Base-python fleet routing must quarantine and arm without pip under PEP 668."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-user-site-routing-")
from pathlib import Path
import tempfile
from unittest import mock

from spendguard.platform import distribution, distribution_user_site


def verify_distribution_base_python_routing(externally_managed=True, fail_install=False):
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / distribution.DISTRIBUTION_BUILD_PROJECT_FILENAME).write_text('[project]\ndependencies = []\n')
        site = root / 'site'
        site.mkdir()
        stale = site / 'stale'
        stale.write_text('old')
        python = str(root / 'python')
        target = {'sha': 'fixture', 'version': 'fixture', 'green_version': 'fixture', 'checkout': str(root)}
        plan = {'site': str(site), 'externally_managed': externally_managed}
        inventory = {'interpreters': [{'python': python, 'kind': 'framework-python'}], 'gaps': []}
        audit = {'consumers': [], 'pruned_at_depth': []}
        probe = {'confirmed': False, 'gate_enforcing': False}
        original_distribution_config_value = distribution.distribution_config_value
        with mock.patch.object(distribution, 'resolve_distribution_target', return_value=target), \
             mock.patch.object(distribution, 'distribution_policy', return_value={'probe_timeout_s': 5, 'install_timeout_s': 5}), \
             mock.patch.object(distribution.consumer_audit, 'audit_consumer_workspaces', return_value=audit), \
             mock.patch.object(distribution.setup, 'discover_distribution_interpreters', return_value=inventory), \
             mock.patch.object(distribution, 'inspect_distribution_install', return_value={}), \
             mock.patch.object(distribution, 'probe_distribution_interpreter', return_value=probe), \
             mock.patch.multiple(distribution, attest_distribution_api_consumers=mock.Mock(return_value=[]), attest_distribution_daemons=mock.Mock(return_value=[])), \
             mock.patch.object(distribution, 'attest_distribution_host', return_value=distribution.distribution_surface_row('host', 'host')), \
             mock.patch.object(distribution, 'prepare_distribution_checkout', return_value=root), \
             mock.patch.object(distribution, 'ensure_distribution_wheel', return_value=root / 'selected.whl'), \
             mock.patch.object(distribution, 'distribution_preflight_requirements', return_value=[]), \
             mock.patch.object(distribution.release, '_git_src', return_value='[project]\nname = "fixture"\nversion = "1"\ndependencies = []\n[build-system]\nrequires = ["setuptools"]\n'), \
             mock.patch.object(distribution, 'distribution_preflight_consumer', side_effect=lambda interpreter, *_, **kwargs: {'surface': interpreter, 'evaluated': True, 'unprovidable_requirements': [], 'pip': {'returncode': 0}}), \
             mock.patch.object(distribution.setup, '_consumer_editable_install_command', return_value=['fixture']), \
             mock.patch.object(distribution.fleet, '_refresh_editable_install') as pip, \
             mock.patch.object(distribution.setup, 'install_hook', return_value=0) as arm, \
             mock.patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'), \
             mock.patch.object(distribution, 'distribution_user_site', create=True) as user_site, \
             mock.patch.object(distribution, 'distribution_config_value', side_effect=lambda key: str(root / 'quarantine') if key in (distribution_user_site.USER_SITE_QUARANTINE_SETTING, distribution_user_site.USER_SITE_RUNTIME_SETTING) else original_distribution_config_value(key)):
            user_site.USER_SITE_QUARANTINE_SETTING = distribution_user_site.USER_SITE_QUARANTINE_SETTING
            user_site.USER_SITE_BACKUP_RETENTION_SETTING = distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING
            user_site.USER_SITE_RUNTIME_SETTING = distribution_user_site.USER_SITE_RUNTIME_SETTING
            user_site.lock_distribution_user_site_processes.return_value = __import__('contextlib').nullcontext()
            user_site.probe_distribution_user_site.return_value = plan
            user_site.recorded_distribution_user_artifacts.return_value = [stale]
            dry = distribution.distribute_fleet(dry_run=True, settings={})
            row = next(row for row in dry['surfaces'] if row['surface'] == python)
            assert row['action_taken'] == ('would-arm-user-hook-no-pip' if externally_managed else 'would-reinstall-editable'), row
            assert row['quarantine_plan'] == [str(stale)]
            assert row['arm_plan'] == str(site.resolve() / 'usercustomize.py')
            user_site.quarantine_distribution_user_artifacts.assert_not_called()
            arm.assert_not_called()
            assert stale.read_text() == 'old'
            if fail_install:
                pip.side_effect = RuntimeError('injected install failure')
            result = distribution.distribute_fleet(settings={})
            if fail_install:
                assert user_site.restore_quarantined_distribution_user_artifacts.call_count == 1, result
            assert user_site.quarantine_distribution_user_artifacts.call_count == 1, result
            if externally_managed:
                arm.assert_not_called()
                user_site.install_selected_distribution_user_hook.assert_called_once_with(
                    python, root / 'selected.whl', target['version'], str(root / 'quarantine'),
                    distribution.setup._install_hook_source_path, 5)
                pip.assert_not_called()
            else:
                user_site.install_selected_distribution_user_hook.assert_not_called()
                if not fail_install:
                    arm.assert_called_once_with(user=True, python=python, install_pkg=False)
                pip.assert_called_once()
    print('distribution base-python routing: PASS')


if __name__ == '__main__':
    import sys
    verify_distribution_base_python_routing(externally_managed='--stacked' not in sys.argv)
    verify_distribution_base_python_routing(externally_managed=False, fail_install=True)
