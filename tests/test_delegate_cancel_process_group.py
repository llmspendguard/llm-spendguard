"""Deterministic guards for cancellation's bounded whole-session reap."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-delegate-cancel-process-group-", enabled=__name__ == "__main__")
import errno
import functools
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

import psutil


PROCESS_GROUP_TEST_HOME = Path(align_test_startup_home("sg-delegate-group-reap-"))
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from spendguard.manage.token_operations import process_group_reaper  # noqa: E402

PROCESS_GROUP_TEST_TERM_GRACE_S = 0.2
PROCESS_GROUP_TEST_KILL_BASE_S = 2.0
PROCESS_GROUP_TEST_SCHEDULER_CUSHION = 15
PROCESS_GROUP_TEST_KILL_GRACE_S = PROCESS_GROUP_TEST_KILL_BASE_S * PROCESS_GROUP_TEST_SCHEDULER_CUSHION
PROCESS_GROUP_TEST_POLL_S = 0.01
PROCESS_GROUP_TEST_READY_TIMEOUT_S = float(os.environ.get("SPENDGUARD_TEST_GROUP_READY_TIMEOUT_S", "60"))
PROCESS_GROUP_TEST_WARNING_CONTEXT = "delegate cancellation regression guard"
PROCESS_GROUP_TEST_DIRECTORY_PREFIX = "sg-cancel-group-reap-"
PROCESS_GROUP_TEST_WRITER_FILENAME_PREFIX = "writer-"
PROCESS_GROUP_TEST_MUTATION_ENV = "SPENDGUARD_TEST_GROUP_REAP_MUTATION"
PROCESS_GROUP_TEST_ONLY_TIMEOUT_ENV = "SPENDGUARD_TEST_GROUP_REAP_ONLY_TIMEOUT"
PROCESS_GROUP_TEST_WORKER_ONLY_MUTATION = "worker-only"
PROCESS_GROUP_TEST_REPOSITORY_DIRECTORY_NAME = "repository"
PROCESS_GROUP_TEST_ENABLED_VALUE = "1"
PROCESS_GROUP_TEST_WRITER_CODE = """
import os,pathlib,signal,sys,time
target=pathlib.Path(sys.argv[1])
signal.signal(signal.SIGTERM, signal.SIG_IGN)
counter=0
(target / (sys.argv[2] + str(counter))).write_text(str(counter))
print(os.getpid(), flush=True)
while True:
    (target / (sys.argv[2] + str(counter))).write_text(str(counter))
    counter += 1
    time.sleep(float(sys.argv[3]))
"""
PROCESS_GROUP_TEST_LEADER_CODE = """
import signal,subprocess,sys,time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child=subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]],
                       stdout=subprocess.PIPE, text=True)
assert int(child.stdout.readline()) == child.pid
print(child.pid, flush=True)
while True: time.sleep(float(sys.argv[4]))
"""
PROCESS_GROUP_TEST_EPERM_SKIP_REASON = (
    "SKIP/UNREVIEWED: CODEX_SANDBOX seatbelt denied process-group signalling or probing with EPERM")


def discard_process_group_reap_warning(_message):
    """Accept an unexpected reaper warning where the surrounding assertion owns the verdict."""


def read_cancel_group_ready_pid(leader):
    """Wait until the writer has installed its handler and written its first file."""
    ready, _, _ = select.select([leader.stdout], [], [], PROCESS_GROUP_TEST_READY_TIMEOUT_S)
    assert ready, "writer readiness handshake timed out"
    return int(leader.stdout.readline())


def assert_cancel_group_has_no_live_members(group_id, descendant_pid):
    """Check actual members when the platform denies a post-exit group probe."""
    try:
        os.killpg(group_id, process_group_reaper.PROCESS_GROUP_LIVENESS_PROBE_SIGNAL)
    except ProcessLookupError as error:
        assert error.errno == errno.ESRCH
    except PermissionError as error:
        assert error.errno == errno.EPERM
        for process in psutil.process_iter(["pid", "status"]):
            try:
                if os.getpgid(process.pid) == group_id:
                    assert process.info["status"] == psutil.STATUS_ZOMBIE, (
                        "cancel returned with a live process-group descendant")
            except (ProcessLookupError, psutil.NoSuchProcess):
                continue
    else:
        raise AssertionError("cancel returned with a live process-group descendant")
    try:
        assert psutil.Process(descendant_pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        pass


@functools.cache
def host_permits_foreign_session_killpg():
    """Return whether this host permits liveness probes against a foreign session group."""
    with tempfile.TemporaryDirectory(prefix=PROCESS_GROUP_TEST_DIRECTORY_PREFIX) as temporary:
        repository = Path(temporary) / PROCESS_GROUP_TEST_REPOSITORY_DIRECTORY_NAME
        repository.mkdir()
        leader = subprocess.Popen(
            [sys.executable, "-c", PROCESS_GROUP_TEST_LEADER_CODE, PROCESS_GROUP_TEST_WRITER_CODE,
             str(repository), PROCESS_GROUP_TEST_WRITER_FILENAME_PREFIX, str(PROCESS_GROUP_TEST_POLL_S)],
            start_new_session=True, stdout=subprocess.PIPE, text=True)
        descendant_pid = None
        try:
            descendant_pid = read_cancel_group_ready_pid(leader)
            try:
                os.killpg(leader.pid, process_group_reaper.PROCESS_GROUP_LIVENESS_PROBE_SIGNAL)
                os.killpg(leader.pid, signal.SIGTERM)
            except PermissionError as error:
                if os.environ.get("CODEX_SANDBOX") == "seatbelt" and error.errno == errno.EPERM:
                    return False
                raise
            denied = []
            original_killpg = os.killpg
            def record_group_signal_denial(group_id, sig):
                try:
                    return original_killpg(group_id, sig)
                except PermissionError as error:
                    denied.append(error.errno)
                    raise
            with patch.object(process_group_reaper.os, "killpg", side_effect=record_group_signal_denial):
                reaped = process_group_reaper.reap_process_group_bounded(
                    leader.pid, terminate_grace_s=PROCESS_GROUP_TEST_TERM_GRACE_S,
                    force_kill_grace_s=PROCESS_GROUP_TEST_KILL_GRACE_S,
                    poll_interval_s=PROCESS_GROUP_TEST_POLL_S,
                    warning_context=PROCESS_GROUP_TEST_WARNING_CONTEXT,
                    emit_warning=discard_process_group_reap_warning)
            if not reaped and os.environ.get("CODEX_SANDBOX") == "seatbelt" and errno.EPERM in denied:
                return False
            assert reaped, "host process-group reap failed"
            return True
        finally:
            try:
                os.killpg(leader.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            if descendant_pid is not None:
                try:
                    os.kill(descendant_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            leader.wait(timeout=PROCESS_GROUP_TEST_KILL_GRACE_S)


def assert_cancel_group_guard_reaps_late_descendant():
    with tempfile.TemporaryDirectory(prefix=PROCESS_GROUP_TEST_DIRECTORY_PREFIX) as temporary:
        repository = Path(temporary) / PROCESS_GROUP_TEST_REPOSITORY_DIRECTORY_NAME
        repository.mkdir()
        leader = subprocess.Popen(
            [sys.executable, "-c", PROCESS_GROUP_TEST_LEADER_CODE, PROCESS_GROUP_TEST_WRITER_CODE,
             str(repository), PROCESS_GROUP_TEST_WRITER_FILENAME_PREFIX, str(PROCESS_GROUP_TEST_POLL_S)],
            start_new_session=True, stdout=subprocess.PIPE, text=True)
        descendant_pid = None
        try:
            descendant_pid = read_cancel_group_ready_pid(leader)
            assert os.getpgid(leader.pid) == leader.pid
            assert os.getpgid(descendant_pid) == leader.pid
            if os.environ.get(PROCESS_GROUP_TEST_MUTATION_ENV) == PROCESS_GROUP_TEST_WORKER_ONLY_MUTATION:
                os.kill(leader.pid, signal.SIGKILL)
                leader.wait(timeout=PROCESS_GROUP_TEST_KILL_GRACE_S)
                reaped = True
            else:
                reaped = process_group_reaper.reap_process_group_bounded(
                    leader.pid, terminate_grace_s=PROCESS_GROUP_TEST_TERM_GRACE_S,
                    force_kill_grace_s=PROCESS_GROUP_TEST_KILL_GRACE_S,
                    poll_interval_s=PROCESS_GROUP_TEST_POLL_S,
                    warning_context=PROCESS_GROUP_TEST_WARNING_CONTEXT,
                    emit_warning=discard_process_group_reap_warning)
            assert reaped is True
            leader.wait(timeout=PROCESS_GROUP_TEST_KILL_GRACE_S)
            assert_cancel_group_has_no_live_members(leader.pid, descendant_pid)
            shutil.rmtree(repository)
            assert not repository.exists()
        finally:
            try:
                os.killpg(leader.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            if descendant_pid is not None:
                try:
                    os.kill(descendant_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            leader.wait(timeout=PROCESS_GROUP_TEST_KILL_GRACE_S)


def assert_cancel_group_timeout_warns_and_returns():
    warnings = []
    monotonic_values = iter((0.0, PROCESS_GROUP_TEST_TERM_GRACE_S,
                             PROCESS_GROUP_TEST_TERM_GRACE_S,
                             PROCESS_GROUP_TEST_TERM_GRACE_S + PROCESS_GROUP_TEST_KILL_GRACE_S))
    with patch.object(process_group_reaper.os, "killpg", return_value=None), \
            patch.object(process_group_reaper, "time", private_module_time(
                    process_group_reaper, monotonic=Mock(side_effect=monotonic_values))):
        reaped = process_group_reaper.reap_process_group_bounded(
            os.getpid(), terminate_grace_s=PROCESS_GROUP_TEST_TERM_GRACE_S,
            force_kill_grace_s=PROCESS_GROUP_TEST_KILL_GRACE_S,
            poll_interval_s=PROCESS_GROUP_TEST_POLL_S,
            warning_context=PROCESS_GROUP_TEST_WARNING_CONTEXT,
            emit_warning=warnings.append)
    assert reaped is False
    assert len(warnings) == 1 and "still alive" in warnings[0] and "may still be writing" in warnings[0]


def assert_cancel_group_denied_probe_requires_dead_members():
    group_id = os.getpid()
    member = Mock(pid=group_id, info={"status": psutil.STATUS_ZOMBIE})
    with patch.object(os, "killpg", side_effect=PermissionError(errno.EPERM, "probe denied")), \
            patch.object(os, "getpgid", return_value=group_id), \
            patch.object(psutil, "process_iter", return_value=[member]), \
            patch.object(psutil, "Process", return_value=Mock(status=Mock(return_value=psutil.STATUS_ZOMBIE))):
        assert_cancel_group_has_no_live_members(group_id, group_id)
        member.info["status"] = psutil.STATUS_RUNNING
        try:
            assert_cancel_group_has_no_live_members(group_id, group_id)
        except AssertionError as error:
            assert "live process-group descendant" in str(error)
        else:
            raise AssertionError("denied probe accepted a live member")


def assert_zombie_group_scan_survives_disappearing_process():
    group_id = os.getpid()
    vanished = Mock(pid=group_id + 1)
    zombie = Mock(pid=group_id + 2, info={"status": process_group_reaper.psutil.STATUS_ZOMBIE})
    child = Mock()
    warnings = []
    def probe(_group, sig):
        if sig == process_group_reaper.PROCESS_GROUP_LIVENESS_PROBE_SIGNAL:
            raise PermissionError(errno.EPERM, "probe denied")
    def membership(pid):
        if pid == vanished.pid:
            raise ProcessLookupError(errno.ESRCH, "process disappeared")
        return group_id
    with patch.object(process_group_reaper.os, "killpg", side_effect=probe), \
            patch.object(process_group_reaper.os, "getpgid", side_effect=membership), \
            patch.object(process_group_reaper.psutil, "process_iter", return_value=[vanished, zombie]):
        assert process_group_reaper.reap_process_group_bounded(
            group_id, PROCESS_GROUP_TEST_TERM_GRACE_S, PROCESS_GROUP_TEST_KILL_GRACE_S,
            PROCESS_GROUP_TEST_POLL_S, PROCESS_GROUP_TEST_WARNING_CONTEXT,
            emit_warning=warnings.append, owned_child=child)
    assert child.poll.called
    assert not warnings
    with patch.object(process_group_reaper.os, "killpg", side_effect=PermissionError(errno.EPERM, "denied")), \
            patch.object(process_group_reaper.os, "getpgid", side_effect=membership), \
            patch.object(process_group_reaper.psutil, "process_iter", return_value=[vanished, zombie]):
        assert process_group_reaper.reap_process_group_bounded(
            group_id, PROCESS_GROUP_TEST_TERM_GRACE_S, PROCESS_GROUP_TEST_KILL_GRACE_S,
            PROCESS_GROUP_TEST_POLL_S, PROCESS_GROUP_TEST_WARNING_CONTEXT,
            emit_warning=warnings.append, owned_child=child)
    assert not warnings
    with patch.object(process_group_reaper.os, "killpg", side_effect=[PermissionError(errno.EPERM, "denied"), None]), \
            patch.object(process_group_reaper.psutil, "process_iter", return_value=[zombie]):
        assert not process_group_reaper.reap_process_group_bounded(
            group_id, PROCESS_GROUP_TEST_TERM_GRACE_S, PROCESS_GROUP_TEST_KILL_GRACE_S,
            PROCESS_GROUP_TEST_POLL_S, PROCESS_GROUP_TEST_WARNING_CONTEXT,
            emit_warning=warnings.append, owned_child=child)
    assert warnings


def assert_empty_group_scan_is_not_zombie_proof():
    with patch.object(process_group_reaper.sys, "platform", "linux"), \
            patch.object(process_group_reaper.psutil, "process_iter", return_value=[]):
        assert not process_group_reaper.process_group_has_only_zombies(os.getpid())


if __name__ == "__main__":
    only_timeout_guard = os.environ.get(PROCESS_GROUP_TEST_ONLY_TIMEOUT_ENV) == PROCESS_GROUP_TEST_ENABLED_VALUE
    if not only_timeout_guard:
        if host_permits_foreign_session_killpg():
            assert_cancel_group_guard_reaps_late_descendant()
        else:
            print(PROCESS_GROUP_TEST_EPERM_SKIP_REASON)
    assert_cancel_group_timeout_warns_and_returns()
    assert_cancel_group_denied_probe_requires_dead_members()
    assert_zombie_group_scan_survives_disappearing_process()
    assert_empty_group_scan_is_not_zombie_proof()
    print("delegate cancel process-group guard: bounded timeout warning passed" if only_timeout_guard else
          "delegate cancel process-group guards: bounded timeout warning passed; real reap passed or skipped loudly")


def assert_linux_zombie_group_is_gone_after_successful_probe():
    with patch.object(process_group_reaper.sys, "platform", "linux"), \
            patch.object(process_group_reaper.os, "killpg", return_value=None), \
            patch.object(process_group_reaper, "process_group_has_only_zombies", return_value=True):
        assert not process_group_reaper.owned_process_group_alive(os.getpid())
        assert process_group_reaper.reap_process_group_bounded(
            os.getpid(), PROCESS_GROUP_TEST_TERM_GRACE_S, PROCESS_GROUP_TEST_KILL_GRACE_S,
            PROCESS_GROUP_TEST_POLL_S, PROCESS_GROUP_TEST_WARNING_CONTEXT,
            emit_warning=discard_process_group_reap_warning)


assert_linux_zombie_group_is_gone_after_successful_probe()
