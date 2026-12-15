"""Pins for push-gate shadow dependency selection."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-shadow-dependency-selection-pins-')
from pathlib import Path
import os
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import shadow_test_selection  # noqa: E402

SHADOW_FIXTURE_GIT_IDENTITY = {'GIT_AUTHOR_NAME': 'Fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.invalid',
                               'GIT_COMMITTER_NAME': 'Fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.invalid'}


def verify_shadow_policy_pins():
    records = {
        'tests/test_a.py': {'paths': ['src/a.py'], 'units': {'src/a.py': ['f']}, 'complete': True},
        'tests/test_b.py': {'paths': ['src/a.py'], 'units': {}, 'complete': True},
        'tests/test_incomplete.py': {'paths': [], 'units': {}, 'complete': False},
    }
    suite = set(records) | {'tests/test_new.py'}
    old = {'src/a.py': 'x = 1\ndef f():\n    return 1\n'}
    new = {'src/a.py': 'x = 2\ndef f():\n    return 2\n'}
    result = shadow_test_selection.shadow_policy_selection({'tests': records}, suite, old, new, {'src/a.py'})
    assert result['conservative'] == suite
    assert result['narrow'] == suite - {'tests/test_b.py'}
    assert result['incomplete'] == {'tests/test_incomplete.py'}
    assert result['new'] == {'tests/test_new.py'}
    for changed, tree in [({'missing.txt'}, {}), ({'src/a.py'}, {'src/a.py': 'def broken('})]:
        forced = shadow_test_selection.shadow_policy_selection({'tests': records}, suite, old, tree, changed)
        assert forced['reason'] and forced['conservative'] == forced['narrow'] == suite
    forced = shadow_test_selection.shadow_policy_selection(None, suite, {}, {}, set())
    assert forced['reason'] and forced['narrow'] == suite


def verify_shadow_import_only_difference_pin():
    test = 'tests/test_import_only.py'
    path = 'src/import_only.py'
    dependency_map = {'tests': {test: {'paths': [path], 'units': {path: ['<module>']}, 'complete': True}}}
    result = shadow_test_selection.shadow_policy_selection(
        dependency_map, {test}, {path: 'value = 1\n'}, {path: 'value = 2\n'}, {path})
    assert test in result['conservative']
    assert test not in result['narrow']


def verify_shadow_worktree_and_status_pin():
    git_env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    git_env.update(SHADOW_FIXTURE_GIT_IDENTITY, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, git_env, clear=True):
        root = Path(directory)
        def git(*args):
            return subprocess.run(['git', *args], cwd=root, check=True, capture_output=True).stdout
        git('init', '-q')
        for name in ('staged.py', 'unstaged.py', 'deleted.txt', 'renamed.txt'):
            (root / name).write_text('original\n')
        git('add', '.')
        git('commit', '-qm', 'fixture')
        commit = git('rev-parse', 'HEAD').decode().strip()
        (root / 'staged.py').write_text('staged\n')
        git('add', 'staged.py')
        (root / 'unstaged.py').write_text('unstaged\n')
        (root / 'untracked.py').write_text('untracked\n')
        (root / 'deleted.txt').unlink()
        git('mv', 'renamed.txt', 'moved.txt')
        with patch.object(shadow_test_selection, 'SHADOW_ROOT', root):
            paths, old, new, statuses = shadow_test_selection.shadow_changed_trees(commit, commit)
        assert {'staged.py', 'unstaged.py', 'untracked.py', 'deleted.txt', 'renamed.txt', 'moved.txt'} <= paths
        assert new['staged.py'] == 'staged\n' and new['unstaged.py'] == 'unstaged\n'
        assert new['untracked.py'] == 'untracked\n' and old['staged.py'] == 'original\n'
        assert any(status.startswith('D') for status in statuses)
        assert any(status.startswith('R') for status in statuses)
        suite = {'tests/test_data.py', 'tests/test_other.py'}
        records = {'tests/test_data.py': {'paths': ['deleted.txt', 'renamed.txt'], 'units': {}, 'complete': True},
                   'tests/test_other.py': {'paths': [], 'units': {}, 'complete': True}}
        for status in statuses:
            if status[0] in ('D', 'R'):
                result = shadow_test_selection.shadow_policy_selection({'tests': records}, suite, old, new, paths, [status])
                assert result['conservative'] == result['narrow'] == suite
                assert status in result['reason']


if __name__ == '__main__':
    verify_shadow_policy_pins()
    verify_shadow_import_only_difference_pin()
    verify_shadow_worktree_and_status_pin()
    print('shadow selection pins passed')
