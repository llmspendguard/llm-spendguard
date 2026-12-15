"""A hung target cannot retain the production user-site lock."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-user-site-lock-deadline-v18-")
import contextlib
import io
import select
import subprocess
import sys
import tempfile
import time
import threading
from pathlib import Path
from unittest import mock

from spendguard.platform import setup
from spendguard.manage.token_operations import process_group_reaper

LOCK_DEADLINE_TEST_SECONDS = 0.1
LOCK_DESCENDANT_READY_TOKEN = "descendant-ready"


def inject_user_site_probe_expiry_after_ready(original_spawn, *args, **kwargs):
    process = original_spawn(*args, **kwargs)

    def communicate_at_injected_deadline(input=None, timeout=None):
        ready, _, _ = select.select([process.stdout], [], [], setup._USER_SITE_INSTALL_PROBE_TIMEOUT_SECONDS)
        assert ready, "probe readiness handshake timed out"
        assert process.stdout.readline().strip() == LOCK_DESCENDANT_READY_TOKEN
        raise subprocess.TimeoutExpired(process.args, timeout)

    process.communicate = communicate_at_injected_deadline
    return process


def guard_user_site_locked_probe_releases_lock_after_timeout():
    with tempfile.TemporaryDirectory() as temporary:
        site = Path(temporary) / 'site'
        entered = threading.Event()
        finished = threading.Event()
        output = io.StringIO()
        original_popen = subprocess.Popen
        original_spawn = process_group_reaper.spawn_recorded_lane_process

        def observe_child_start(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            entered.set()
            return child

        def run_locked_probe():
            with contextlib.redirect_stdout(output):
                try:
                    with setup.lock_distribution_user_site_processes(site):
                        setup._run_user_site_locked_probe(
                            [sys.executable, '-c', 'import sys,threading; print(sys.argv[1], flush=True); '
                             'threading.Event().wait()', LOCK_DESCENDANT_READY_TOKEN])
                except TimeoutError as exc:
                    print(exc)
            finished.set()

        with mock.patch.object(setup.config, '_cfg_get', return_value=LOCK_DEADLINE_TEST_SECONDS), \
                mock.patch.object(subprocess, 'Popen', side_effect=observe_child_start), \
                mock.patch.object(process_group_reaper, 'spawn_recorded_lane_process',
                                  side_effect=lambda *a, **kw: inject_user_site_probe_expiry_after_ready(
                                      original_spawn, *a, **kw)):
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
                       "print(sys.argv[3], flush=True); "
                       "threading.Event().wait()")
        original_spawn = process_group_reaper.spawn_recorded_lane_process

        with mock.patch.object(process_group_reaper, 'spawn_recorded_lane_process',
                               side_effect=lambda *a, **kw: inject_user_site_probe_expiry_after_ready(
                                   original_spawn, *a, **kw)):
            try:
                setup._run_user_site_locked_probe([sys.executable, '-c', parent_code, str(pid_file), child_code,
                                                  LOCK_DESCENDANT_READY_TOKEN])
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
