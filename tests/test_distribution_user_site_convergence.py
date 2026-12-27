"""Record-backed user-site convergence preserves every unrelated byte."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-user-site-convergence-")
import csv
import json
import math
import subprocess
import sys
from pathlib import Path
import tempfile
import threading
from unittest import mock
import time
from _private_module_time import private_module_time
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.platform.distribution_user_site import (
    probe_distribution_user_site, quarantine_distribution_user_artifacts,
    recorded_distribution_user_artifacts, lock_distribution_user_site_processes, _USER_SITE_LOCK_FILENAME,
)

SITE_LOCK_TEST_DEADLINE_S = 0.01


def assert_distribution_site_virtual_poll_budgets(durations):
    assert durations and all(
        duration and math.isclose(duration, min(duration, SITE_LOCK_TEST_DEADLINE_S))
        for duration in durations
    ), durations


def verify_distribution_user_site_convergence():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        site = root / 'site'
        site.mkdir()
        unrelated = {'neighbor.py': b'neighbor\x00', '__editable__.llm_spendguard-foreign.pth': b'foreign',
                     'neighbor.dist-info/METADATA': b'Name: neighbor\n'}
        for name, content in unrelated.items():
            path = site / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        package = site / 'spendguard' / '__init__.py'
        package.parent.mkdir()
        package.write_text('old')
        for version in ('1', '2', '3', '4'):
            metadata = site / f'llm_spendguard-{version}.dist-info'
            metadata.mkdir()
            (metadata / 'METADATA').write_text('Name: llm-spendguard\n')
            pth = site / f'__editable__.llm_spendguard-{version}.pth'
            finder = site / f'__editable___llm_spendguard_{version}_finder.py'
            pth.write_text('old')
            finder.write_text('old')
            with (metadata / 'RECORD').open('w', newline='') as handle:
                writer = csv.writer(handle)
                for path in (pth, finder, package):
                    writer.writerow([str(path.relative_to(site)), '', ''])
        before = {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}
        artifacts = recorded_distribution_user_artifacts(site)
        assert len(artifacts) == 13
        assert before == {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}
        quarantine = quarantine_distribution_user_artifacts(site, artifacts, root / 'quarantine')
        assert sum(not entry.get('copied') for entry in json.loads(
            (quarantine / 'audit.json').read_text())['entries']) == len(artifacts)
        for name, content in unrelated.items():
            assert (site / name).read_bytes() == content
        for path in artifacts:
            assert not path.exists()
            assert (quarantine / path.relative_to(site)).exists()
        # A failed move must not leave a partially retired installation behind.
        from spendguard.platform import distribution_user_site as user_site
        first = site / 'rollback-first'
        second = site / 'rollback-second'
        first.write_text('first')
        second.write_text('second')
        real_move = user_site.shutil.move
        def fail_second_move(source, destination):
            if str(source) == str(second):
                raise OSError('injected move failure')
            return real_move(source, destination)
        with mock.patch.object(user_site.shutil, 'move', side_effect=fail_second_move):
            try:
                quarantine_distribution_user_artifacts(site, [first, second], root / 'quarantine')
            except OSError:
                pass
            else:
                raise AssertionError('injected failure was ignored')
        assert first.read_text() == 'first' and second.read_text() == 'second'
        # The lock is visible across process boundaries, including path aliases.
        alias = root / 'site-alias'
        alias.symlink_to(site, target_is_directory=True)
        lock_root = root / 'locks'
        child = """import fcntl,pathlib,sys
site,filename=sys.argv[1:]
with (pathlib.Path(site).resolve()/filename).open('a') as handle:
 try: fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
 except BlockingIOError: sys.exit(1)
"""
        with lock_distribution_user_site_processes(site, lock_root):
            from spendguard.platform import setup
            site_lock = setup._USER_SITE_THREAD_LOCKS[site.resolve()]
            lock_attempts = []

            class ObservedHeldSiteLock:
                def acquire(self, *, timeout):
                    unexpectedly_acquired = site_lock.acquire(blocking=False)
                    if unexpectedly_acquired:
                        site_lock.release()
                    lock_attempts.append((timeout, not unexpectedly_acquired))
                    return False

            failures = []
            def attempt_timed_distribution_site_lock():
                try:
                    with lock_distribution_user_site_processes(site, timeout=SITE_LOCK_TEST_DEADLINE_S):
                        pass
                except TimeoutError as exc:
                    failures.append(str(exc))
            contender = threading.Thread(target=attempt_timed_distribution_site_lock)
            with mock.patch.dict(setup._USER_SITE_THREAD_LOCKS, {site.resolve(): ObservedHeldSiteLock()}):
                contender.start()
                contender.join(timeout=scaled_test_hang_guard_seconds())
            assert not contender.is_alive() and failures and 'user-site lock straggler' in failures[0]
            assert lock_attempts == [(SITE_LOCK_TEST_DEADLINE_S, True)], lock_attempts
            locked = subprocess.run([sys.executable, '-c', child, str(alias), _USER_SITE_LOCK_FILENAME], check=False)
            assert locked.returncode != 0
        clock_now = [time.monotonic()]
        lock_sleeps = []

        def observe_site_lock_poll(duration):
            lock_sleeps.append(duration)
            clock_now[0] += duration

        with mock.patch.object(setup.fcntl, 'flock', side_effect=BlockingIOError), \
             mock.patch.object(setup, 'time', private_module_time(
                 setup, monotonic=lambda: clock_now[0], sleep=observe_site_lock_poll)):
            try:
                with lock_distribution_user_site_processes(site, timeout=SITE_LOCK_TEST_DEADLINE_S):
                    raise AssertionError('flock unexpectedly acquired')
            except TimeoutError as exc:
                assert 'user-site lock straggler' in str(exc)
        assert_distribution_site_virtual_poll_budgets(lock_sleeps)
        unlocked = subprocess.run([sys.executable, '-c', child, str(alias), _USER_SITE_LOCK_FILENAME], check=False)
        assert unlocked.returncode == 0
        stdlib = root / 'stdlib'
        stdlib.mkdir()
        (stdlib / 'EXTERNALLY-MANAGED').touch()
        interpreter = root / 'fixture-python'
        interpreter.write_text('#!/bin/sh\nprintf \'%s\\n\' ' + "'" + json.dumps({'site': str(site), 'stdlib': str(stdlib)}) + "'\n")
        interpreter.chmod(0o755)
        assert probe_distribution_user_site(str(interpreter), 10)['externally_managed']
    print('distribution user-site convergence: PASS')


if __name__ == '__main__':
    verify_distribution_user_site_convergence()
