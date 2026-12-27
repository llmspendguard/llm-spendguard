"""Guard descriptor validation and group preservation during publication."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-publish-descriptor-v20c-")
import errno
import multiprocessing
import os
import stat
import tempfile
from pathlib import Path
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.platform import distribution_user_site as site

PUBLISH_SETGID_MODE = 0o2755


def exercise_distribution_fifo_swap_child(root, result, finished):
    target = Path(root) / 'destination'
    target.write_text('original')
    real_open = os.open
    reader = None

    def swap_distribution_destination(path, flags, *args, **kwargs):
        nonlocal reader
        if path == target:
            target.unlink()
            os.mkfifo(target)
            reader = real_open(target, os.O_RDONLY | os.O_NONBLOCK)
        return real_open(path, flags, *args, **kwargs)

    try:
        with patch.object(site.os, 'geteuid', return_value=target.stat().st_uid + 1), \
             patch.object(site.os, 'open', side_effect=swap_distribution_destination):
            try:
                site.publish_distribution_private_text(target, 'unsafe')
            except RuntimeError as error:
                result.put(('gap' in str(error), os.read(reader, 4096)))
            else:
                result.put((False, os.read(reader, 4096)))
    finally:
        if reader is not None:
            os.close(reader)
        finished.set()


def exercise_distribution_fifo_descriptor_guard():
    with tempfile.TemporaryDirectory() as root:
        finished = multiprocessing.Event()
        result = multiprocessing.Queue()
        process = multiprocessing.Process(target=exercise_distribution_fifo_swap_child,
                                          args=(root, result, finished))
        process.start()
        try:
            assert finished.wait(scaled_test_hang_guard_seconds()), 'FIFO publication blocked'
            process.join(scaled_test_hang_guard_seconds())
            assert process.exitcode == 0
            assert result.get() == (True, b'')
        finally:
            if process.is_alive():
                process.terminate()
                process.join(scaled_test_hang_guard_seconds())


def exercise_distribution_publish_setgid_guard():
    with tempfile.TemporaryDirectory() as root:
        target = Path(root) / 'destination'
        target.write_text('original')
        target.chmod(PUBLISH_SETGID_MODE)
        if stat.S_IMODE(target.stat().st_mode) != PUBLISH_SETGID_MODE:
            print('distribution setgid guard: SKIP (filesystem refused fixture setgid mode)')
        else:
            site.publish_distribution_private_text(target, 'updated')
            assert stat.S_IMODE(target.stat().st_mode) == PUBLISH_SETGID_MODE
        original_gid = target.stat().st_gid
        real_fstat = os.fstat
        real_fchmod = os.fchmod
        real_lstat = Path.lstat
        simulated_mode = [0]

        def capture_setgid_publish_mode(descriptor, mode):
            simulated_mode[0] = mode
            real_fchmod(descriptor, mode)

        def setgid_destination_snapshot(path):
            values = list(real_lstat(path))
            values[0] = stat.S_IFREG | PUBLISH_SETGID_MODE
            return os.stat_result(values)

        def differing_setgid_temporary_gid(descriptor):
            values = list(real_fstat(descriptor))
            values[5] = original_gid + 1
            return os.stat_result(values)

        def clear_setgid_on_group_change(descriptor, uid, gid):
            simulated_mode[0] &= ~stat.S_ISGID
            real_fchmod(descriptor, simulated_mode[0])

        with patch.object(Path, 'lstat', autospec=True, side_effect=setgid_destination_snapshot), \
             patch.object(site.os, 'fstat', side_effect=differing_setgid_temporary_gid), \
             patch.object(site.os, 'fchmod', side_effect=capture_setgid_publish_mode), \
             patch.object(site.os, 'fchown', side_effect=clear_setgid_on_group_change):
            site.publish_distribution_private_text(target, 'updated')
        assert simulated_mode[0] == PUBLISH_SETGID_MODE


def exercise_distribution_publish_group_guard():
    with tempfile.TemporaryDirectory() as root:
        target = Path(root) / 'destination'
        target.write_text('original')
        original_gid = target.stat().st_gid
        real_fstat = os.fstat
        real_fchown = os.fchown

        def differing_distribution_temporary_gid(descriptor):
            actual = real_fstat(descriptor)
            values = list(actual)
            values[5] = original_gid + 1
            return os.stat_result(values)

        with patch.object(site.os, 'fstat', side_effect=differing_distribution_temporary_gid), \
             patch.object(site.os, 'fchown', wraps=real_fchown) as chown:
            site.publish_distribution_private_text(target, 'updated')
        chown.assert_called_once()
        assert target.stat().st_gid == original_gid
        assert target.read_text() == 'updated'

        inode = target.stat().st_ino
        with patch.object(site.os, 'fstat', side_effect=[os.stat_result((*target.stat()[:5], original_gid + 1,
                                          *target.stat()[6:])), target.stat()]), \
             patch.object(site.os, 'fchown', side_effect=PermissionError(errno.EPERM, 'denied')) as chown:
            site.publish_distribution_private_text(target, 'fallback')
        chown.assert_called_once()
        assert target.stat().st_ino == inode
        assert target.stat().st_gid == original_gid
        assert target.read_text() == 'fallback'


if __name__ == '__main__':
    exercise_distribution_publish_setgid_guard()
    exercise_distribution_fifo_descriptor_guard()
    exercise_distribution_publish_group_guard()
    print('distribution descriptor and group guards: PASS')
