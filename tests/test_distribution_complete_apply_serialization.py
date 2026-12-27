"""Concurrent fleet applies serialize the whole shared user-site transaction."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-complete-apply-serialization-")
import contextlib
import multiprocessing
import os
from pathlib import Path
import tempfile
from unittest import mock

from _runner_budget_calibration import scaled_test_hang_guard_seconds
from spendguard.platform import distribution

APPLY_EVENT_WAIT_SECONDS = 10


def _run_serialized_distribution_apply(root, name, entered, attempted, release, events, results):
    root = Path(root)
    home = root / name
    home.mkdir()
    os.environ['SPENDGUARD_HOME'] = str(home)
    site = root / 'site'
    python = str(root / 'fixture-python')
    target = {'sha': 'fixture', 'version': 'fixture', 'green_version': 'fixture', 'checkout': str(root)}
    policy = {'probe_timeout_s': APPLY_EVENT_WAIT_SECONDS, 'install_timeout_s': APPLY_EVENT_WAIT_SECONDS}
    original_lock = distribution.distribution_user_site.lock_distribution_user_site_processes
    original_config = distribution.distribution_config_value
    installed = False

    def observe_lock(site_path, quarantine_root):
        return original_lock(site_path, quarantine_root)

    original_flock = distribution.distribution_user_site.fcntl.flock

    def observe_lock_contention(*args, **kwargs):
        try:
            return original_flock(*args, **kwargs)
        except BlockingIOError:
            if name == 'second':
                attempted.set()
            raise

    def prepare_runtime(*args, **kwargs):
        events.put((name, 'begin'))
        entered.set()
        if name == 'first' and not release.wait(scaled_test_hang_guard_seconds()):
            raise RuntimeError('first apply was not released')
        return root / 'runtime'

    def install_hook(*args, **kwargs):
        nonlocal installed
        installed = True
        (site / 'usercustomize.py').write_text(name)
        events.put((name, 'end'))
        return 0

    def probe_fixture(*args):
        if installed:
            return {'confirmed': True, 'gate_enforcing': True, 'version': target['version'],
                    'metadata_version': target['version'], 'sha': target['sha'], 'dirty': False}
        return {'confirmed': False, 'gate_enforcing': False}

    def resolve_config(key):
        if key in (distribution.distribution_user_site.USER_SITE_QUARANTINE_SETTING,
                   distribution.distribution_user_site.USER_SITE_RUNTIME_SETTING):
            return str(home / key)
        return original_config(key)

    with contextlib.ExitStack() as stack:
        def patch(owner, key, **kwargs):
            stack.enter_context(mock.patch.object(owner, key, **kwargs))
        patch(distribution, 'distribution_config_value', side_effect=resolve_config)
        patch(distribution, 'resolve_distribution_target', return_value=target)
        patch(distribution, 'distribution_policy', return_value=policy)
        patch(distribution.consumer_audit, 'audit_consumer_workspaces', return_value={'consumers': [], 'pruned_at_depth': []})
        patch(distribution, 'discover_distribution_inventory', return_value=({'interpreters': [{'python': python, 'kind': 'framework-python'}], 'gaps': []}, None))
        patch(distribution, 'inspect_distribution_install', return_value={})
        patch(distribution, 'probe_distribution_interpreter', side_effect=probe_fixture)
        patch(distribution, 'attest_distribution_api_consumers', return_value=[])
        patch(distribution, 'attest_distribution_daemons', return_value=[])
        patch(distribution, 'attest_distribution_host', return_value=distribution.distribution_surface_row('host', 'host'))
        patch(distribution, 'prepare_distribution_checkout', return_value=root)
        patch(distribution, 'ensure_distribution_wheel', return_value=root / 'selected.whl')
        patch(distribution, 'distribution_preflight_requirements', return_value=[])
        patch(distribution, 'distribution_preflight_consumer', side_effect=lambda candidate, *args, **kwargs: {'surface': candidate, 'evaluated': True, 'unprovidable_requirements': []})
        patch(distribution, 'evaluate_distribution_preflight', return_value=(root / 'selected.whl', {'evaluated': True, 'passed': True, 'failures': [], 'surfaces': []}))
        patch(distribution.fleet, 'registered_interpreters', return_value=[])
        patch(distribution.fleet, 'interpreter_registration_refusal', return_value=None)
        patch(distribution.fleet, 'running_consumers', return_value=[])
        patch(distribution.fleet, 'fleet_retired_identity_count', return_value=0)
        patch(distribution.distribution_user_site, 'probe_distribution_user_site', return_value={'site': str(site), 'externally_managed': True})
        patch(distribution.distribution_user_site, 'lock_distribution_user_site_processes', side_effect=observe_lock)
        patch(distribution.distribution_user_site.fcntl, 'flock', side_effect=observe_lock_contention)
        patch(distribution.distribution_user_site, 'prepare_selected_distribution_user_runtime', side_effect=prepare_runtime)
        patch(distribution.distribution_user_site, 'install_selected_distribution_user_hook', side_effect=install_hook)
        stack.enter_context(mock.patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'))
        results.put((name, distribution.distribute_fleet(settings={})))


def verify_complete_distribution_applies_serialize():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / 'site').mkdir()
        context = multiprocessing.get_context('spawn')
        events, results = context.Queue(), context.Queue()
        entered_first, entered_second, attempted_second, release = (context.Event() for _ in range(4))
        first = context.Process(target=_run_serialized_distribution_apply, args=(root, 'first', entered_first, attempted_second, release, events, results))
        second = context.Process(target=_run_serialized_distribution_apply, args=(root, 'second', entered_second, attempted_second, release, events, results))
        first.start()
        try:
            guard = scaled_test_hang_guard_seconds()
            assert entered_first.wait(guard), 'first apply did not enter transaction'
            second.start()
            assert attempted_second.wait(guard), 'second apply did not observe lock contention'
            assert first.is_alive() and second.is_alive() and not release.is_set()
            assert not entered_second.is_set(), 'second apply entered before first finished'
        finally:
            release.set()
            first.join(scaled_test_hang_guard_seconds())
            if second.pid is not None:
                second.join(scaled_test_hang_guard_seconds())
        assert first.exitcode == 0 and second.exitcode == 0, (first.exitcode, second.exitcode)
        ordered = [events.get(timeout=scaled_test_hang_guard_seconds()) for _ in range(4)]
        assert ordered == [('first', 'begin'), ('first', 'end'), ('second', 'begin'), ('second', 'end')], ordered
        assert (root / 'site' / 'usercustomize.py').read_text() == 'second'
        results_by_home = dict(results.get(timeout=scaled_test_hang_guard_seconds()) for _ in range(2))
        for name in ('first', 'second'):
            row = next(row for row in results_by_home[name]['surfaces'] if row['surface'] == str(root / 'fixture-python'))
            assert row['action_taken'] == 'user-hook-no-pip', row


if __name__ == '__main__':
    verify_complete_distribution_applies_serialize()
    print('[OK] complete shared user-site applies serialize')
