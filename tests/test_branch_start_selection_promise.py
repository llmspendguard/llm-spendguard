"""A pull request selects changes since its branch point with an older main map."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-branch-start-selection-')

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import test_selection_plan as branch_start_plan  # noqa: E402
from test_known_path_changes_select_few_tests import (  # noqa: E402
    CHANGELOG_READER, INCOMPLETE_TEST, PRODUCT_TEST, ScratchSelectionRepository,
)
from scripts.test.test_selection_policy import CORE_TEST_REASONS  # noqa: E402

MAIN_ADDED_TEST = 'tests/test_main_added.py'
MAIN_GLOBAL_PATH = 'tests/conftest.py'


def test_branch_start_selection_promise():
    with tempfile.TemporaryDirectory(prefix='sg-branch-start-promise-') as directory:
        repository = ScratchSelectionRepository(directory)
        repository.maps[repository.base]['tests'][CHANGELOG_READER]['paths'].append(PRODUCT_TEST)
        merge_base = repository.commit({MAIN_GLOBAL_PATH: 'main setup\n',
                                        MAIN_ADDED_TEST: 'print("main test")\n'}, publish_map=False)
        repository.git('checkout', '-q', '-b', 'feature')
        repository.write({PRODUCT_TEST: 'print("changed on branch")\n'})
        repository.git('add', '-A')
        repository.git('commit', '-q', '-m', 'change test')

        selection = repository.select()
        expected = {*CORE_TEST_REASONS, INCOMPLETE_TEST, PRODUCT_TEST, CHANGELOG_READER, MAIN_ADDED_TEST}
        assert not selection['full'], selection
        assert set(selection['tests']) == expected, sorted(set(selection['tests']) ^ expected)
        assert f'changed since {merge_base}; map from {repository.base}' in selection['reason']

        repository.write({MAIN_GLOBAL_PATH: 'branch setup\n'})
        own_global_change = repository.select()
        assert own_global_change['full'] and not own_global_change['gap'], own_global_change
        assert 'always-full path' in own_global_change['reason'], own_global_change

        def unavailable_merge_base(repo, *args):
            if args[0] == 'merge-base':
                raise subprocess.CalledProcessError(1, ['git', *args])
            raise AssertionError(f'unexpected git command after merge-base failure: {args}')

        with patch.object(branch_start_plan, 'selection_git', side_effect=unavailable_merge_base):
            missing = branch_start_plan.get_merge_base_selection(repository.root)
            assert missing['full'] and missing['gap'], missing
            assert 'merge-base' in missing['reason'], missing
            timings = Path(directory) / 'timings.json'
            timings.write_text(json.dumps({'durations': {}, 'shard_count': 1}))
            argv = ['plan', '--output', str(Path(directory) / 'plan.json'),
                    '--timings', str(timings), '--timings-output', str(Path(directory) / 'selected-timings.json')]
            output = StringIO()
            previous = Path.cwd()
            try:
                os.chdir(repository.root)
                with patch.object(sys, 'argv', argv), redirect_stdout(output):
                    branch_start_plan.selection_plan_cli()
            finally:
                os.chdir(previous)
            assert 'selected ' in output.getvalue() and 'reason merge-base' in output.getvalue()
            assert 'changed since unavailable; map from unavailable' in output.getvalue(), output.getvalue()


if __name__ == '__main__':
    test_branch_start_selection_promise()
    print('PASS branch start selection promise')
