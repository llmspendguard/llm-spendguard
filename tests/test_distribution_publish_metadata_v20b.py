"""Guard metadata and destination safety for all shared publisher callers."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-publish-metadata-v20b-")
import os
import stat
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.platform import distribution_user_site as site
from spendguard.platform import setup


def exercise_distribution_publish_metadata():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for name in ('usercustomize.py', setup._PTH_NAME, site.USER_SITE_AUDIT_FILENAME):
            target = root / name
            target.write_text('old')
            target.chmod(0o644)
            site.publish_distribution_private_text(target, 'new')
            assert stat.S_IMODE(target.stat().st_mode) == 0o644, name
            assert target.read_text() == 'new'
        target = root / 'new'
        previous = os.umask(0o027)
        try:
            site.publish_distribution_private_text(target, 'new')
        finally:
            os.umask(previous)
        assert stat.S_IMODE(target.stat().st_mode) == 0o640
        target.chmod(0o644)
        inode = target.stat().st_ino
        with patch.object(site.os, 'geteuid', return_value=target.stat().st_uid + 1):
            site.publish_distribution_private_text(target, 'other owner')
        assert target.stat().st_ino == inode
        assert stat.S_IMODE(target.stat().st_mode) == 0o644
        assert target.read_text() == 'other owner'
        link = root / 'link'
        link.symlink_to(target)
        try:
            site.publish_distribution_private_text(link, 'unsafe')
        except RuntimeError as error:
            assert 'gap' in str(error)
        else:
            raise AssertionError('symlink accepted')
        assert target.read_text() == 'other owner'


def exercise_distribution_hook_publish_modes():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        interpreter = root / 'bin' / 'python'
        interpreter.parent.mkdir()
        interpreter.touch()
        hook = root / setup._SITECUSTOMIZE_HOOK_NAME
        pth = root / setup._PTH_NAME
        for target in (hook, pth):
            target.write_text(setup._SENTINEL)
            target.chmod(0o644)
        with patch.object(setup, '_interpreter_purelib', return_value=str(root)), \
             patch.object(setup, '_startup_gate_active', return_value=False), \
             patch.object(setup, '_resolved_sitecustomize', return_value=None):
            setup._install_hook_source_path_locked(root, venv=str(root), install_pkg=False)
        for target in (hook, pth):
            assert stat.S_IMODE(target.stat().st_mode) == 0o644, target


if __name__ == '__main__':
    exercise_distribution_publish_metadata()
    exercise_distribution_hook_publish_modes()
    print('distribution publish metadata: PASS')
