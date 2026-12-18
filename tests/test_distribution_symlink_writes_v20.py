"""Regression guards for fixed-name quarantine and shared-site writes."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-symlink-writes-v20-")
import json
import tempfile
from pathlib import Path

from spendguard.platform import distribution_user_site as user_site
from spendguard.platform import setup


def exercise_distribution_symlink_write_guards(module=user_site):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        victim = root / 'victim'
        original = 'unchanged'
        victim.write_text(original)
        journal = root / module.USER_SITE_INTENT_JOURNAL_FILENAME
        journal.write_text(json.dumps({'event': 'intent'}) + '\n')
        journal.with_suffix('.tmp').symlink_to(victim)
        module.adopt_distribution_quarantine_audits(root, 'root')
        assert victim.read_text() == original
        audit = root / module.USER_SITE_AUDIT_FILENAME
        audit.with_suffix('.tmp').symlink_to(victim)
        module.write_distribution_restore_audit(audit, {})
        assert victim.read_text() == original
        module.verify_distribution_quarantine_root = lambda root: 'root'
        for name, action in (
            (module.USER_SITE_INTENT_JOURNAL_FILENAME,
             lambda: module.append_distribution_staging_intent(root, {'event': 'intent'})),
            (module.USER_SITE_REMOVAL_AUDIT_FILENAME,
             lambda: module.record_distribution_quarantine_removal(root / 'entry', 'state', 'reason')),
        ):
            target = root / name
            target.unlink(missing_ok=True)
            target.symlink_to(victim)
            try:
                action()
            except (RuntimeError, OSError):
                pass
            assert victim.read_text() == original


def exercise_distribution_site_lock_symlink_guard():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        victim = root / 'victim'
        victim.write_text('unchanged')
        (root / setup._USER_SITE_LOCK_FILENAME).symlink_to(victim)
        try:
            with setup.lock_distribution_user_site_processes(root):
                raise AssertionError('symlinked lock accepted')
        except OSError:
            pass
        assert victim.read_text() == 'unchanged'


def exercise_distribution_hook_symlink_guard():
    from types import SimpleNamespace
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        victim = root / 'victim'
        original = setup._SENTINEL
        victim.write_text(original)
        (root / 'usercustomize.py').symlink_to(victim)
        probe = setup._run_user_site_locked_probe
        setup._run_user_site_locked_probe = lambda *args, **kwargs: SimpleNamespace(stdout=str(root))
        try:
            assert setup._install_hook_source_path_locked(root, user=True) == 1
            assert victim.read_text() == original
            hook = root / 'usercustomize.py'
            hook.unlink()
            (root / setup._PTH_NAME).symlink_to(victim)
            interpreter = root / 'bin' / 'python'
            interpreter.parent.mkdir()
            interpreter.touch()
            purelib = setup._interpreter_purelib
            setup._interpreter_purelib = lambda target: str(root)
            try:
                assert setup._install_hook_source_path_locked(root, venv=str(root), install_pkg=False) == 1
                assert victim.read_text() == original
            finally:
                setup._interpreter_purelib = purelib
        finally:
            setup._run_user_site_locked_probe = probe


if __name__ == '__main__':
    exercise_distribution_symlink_write_guards()
    exercise_distribution_site_lock_symlink_guard()
    exercise_distribution_hook_symlink_guard()
    print('distribution symlink write guards: PASS')
