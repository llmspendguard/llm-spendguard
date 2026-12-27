"""Concurrent external quarantine root creation publishes one trusted marker."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-quarantine-creation-')
import fcntl
import multiprocessing
import os
import tempfile
from pathlib import Path
from unittest import mock
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.platform import distribution_user_site



def guard_distribution_external_quarantine_creation_order():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        home = root / 'configured-home'
        quarantine = root / 'outside' / 'quarantine'
        quarantine.parent.mkdir()
        context = multiprocessing.get_context('fork')
        created = context.Event()
        second_attempted = context.Event()
        original_mkdir = Path.mkdir
        original_flock = fcntl.flock
        results = context.Queue()

        def pause_creator(path, *args, **kwargs):
            result = original_mkdir(path, *args, **kwargs)
            if path == quarantine and multiprocessing.current_process().name == 'creator':
                created.set()
                assert second_attempted.wait(scaled_test_hang_guard_seconds())
            return result

        def observe_second_lock(fd, operation):
            if multiprocessing.current_process().name == 'contender' and operation == fcntl.LOCK_EX:
                opened = os.fstat(fd)
                target = quarantine.stat()
                if (opened.st_dev, opened.st_ino) == (target.st_dev, target.st_ino):
                    result = original_flock(fd, operation)
                    second_attempted.set()
                    return result
                second_attempted.set()
            return original_flock(fd, operation)

        def create_root():
            try:
                results.put(('ok', distribution_user_site.verify_distribution_quarantine_root(quarantine, create=True)))
            except Exception as error:
                results.put(('error', str(error)))

        with mock.patch('spendguard.platform.host_scheduler_boundary.configured_distribution_quarantine_home', return_value=home), \
                mock.patch.object(Path, 'mkdir', pause_creator), \
                mock.patch.object(fcntl, 'flock', observe_second_lock):
            creator = context.Process(target=create_root, name='creator')
            contender = context.Process(target=create_root, name='contender')
            started = []
            try:
                creator.start()
                started.append(creator)
                assert created.wait(scaled_test_hang_guard_seconds())
                contender.start()
                started.append(contender)
                for process in started:
                    process.join(scaled_test_hang_guard_seconds())
                assert all(not process.is_alive() for process in started)
                outcomes = [results.get(timeout=scaled_test_hang_guard_seconds()) for _ in started]
                assert all(status == 'ok' for status, _ in outcomes), outcomes
                assert len({value for _, value in outcomes}) == 1
            finally:
                for process in started:
                    if process.is_alive():
                        process.terminate()
                        process.join()
                results.close()


if __name__ == '__main__':
    guard_distribution_external_quarantine_creation_order()
    print('[OK] external quarantine creation order')
