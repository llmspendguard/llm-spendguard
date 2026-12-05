"""A hung target cannot retain the production user-site lock."""
import contextlib
import io
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest import mock

from spendguard.platform import setup

LOCK_DEADLINE_TEST_SECONDS = 0.1


def guard_user_site_locked_probe_releases_lock_after_timeout():
    with tempfile.TemporaryDirectory() as temporary:
        site = Path(temporary) / 'site'
        entered = threading.Event()
        finished = threading.Event()
        output = io.StringIO()
        original_popen = subprocess.Popen

        def observe_child_start(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            entered.set()
            return child

        def run_locked_probe():
            with contextlib.redirect_stdout(output):
                try:
                    with setup.lock_distribution_user_site_processes(site):
                        setup._run_user_site_locked_probe(
                            [sys.executable, '-c', 'import threading; threading.Event().wait()'])
                except TimeoutError as exc:
                    print(exc)
            finished.set()

        with mock.patch.object(setup.config, '_cfg_get', return_value=LOCK_DEADLINE_TEST_SECONDS), \
                mock.patch.object(subprocess, 'Popen', side_effect=observe_child_start):
            worker = threading.Thread(target=run_locked_probe)
            worker.start()
            assert entered.wait(timeout=setup._USER_SITE_INSTALL_PROBE_TIMEOUT_SECONDS)
            assert finished.wait(timeout=setup._USER_SITE_INSTALL_PROBE_TIMEOUT_SECONDS)
            worker.join()
        assert 'user_site_locked_probe_timeout' in output.getvalue()
        with setup.lock_distribution_user_site_processes(site):
            pass


if __name__ == '__main__':
    guard_user_site_locked_probe_releases_lock_after_timeout()
    print('PASS user-site lock deadline')
