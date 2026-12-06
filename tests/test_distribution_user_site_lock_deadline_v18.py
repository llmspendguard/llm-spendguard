"""A hung target cannot retain the production user-site lock."""
import contextlib
import io
import subprocess
import sys
import tempfile
import time
import threading
from pathlib import Path
from unittest import mock

from spendguard.platform import setup

LOCK_DEADLINE_TEST_SECONDS = 0.1
LOCK_DESCENDANT_START_TIMEOUT_SECONDS = 2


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


def guard_user_site_locked_probe_reaps_descendant_group():
    with tempfile.TemporaryDirectory() as temporary:
        pid_file = Path(temporary) / "child.pid"
        child_code = "import threading; threading.Event().wait()"
        parent_code = ("import pathlib,subprocess,sys,threading; "
                       "p=subprocess.Popen([sys.executable, '-c', sys.argv[2]]); "
                       "pathlib.Path(sys.argv[1]).write_text(str(p.pid)); "
                       "threading.Event().wait()")
        with mock.patch.object(setup.config, '_cfg_get', return_value=LOCK_DESCENDANT_START_TIMEOUT_SECONDS):
            try:
                setup._run_user_site_locked_probe([sys.executable, '-c', parent_code, str(pid_file), child_code])
            except TimeoutError:
                pass
            else:
                raise AssertionError("probe did not expire")
        pid = int(pid_file.read_text())
        import psutil
        deadline = time.monotonic() + setup._USER_SITE_INSTALL_PROBE_TIMEOUT_SECONDS
        while psutil.pid_exists(pid) and time.monotonic() < deadline:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                break
            time.sleep(LOCK_DEADLINE_TEST_SECONDS)
        assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE


if __name__ == '__main__':
    guard_user_site_locked_probe_releases_lock_after_timeout()
    guard_user_site_locked_probe_reaps_descendant_group()
    print('PASS user-site lock deadline')
