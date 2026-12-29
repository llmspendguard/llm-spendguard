"""Changes to paths with a known mapping must never select the full suite.

Each case runs the real planner in a scratch Git repository; only the download
of the published dependency map is replaced.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-known-path-selection-')
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

REPOSITORY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPOSITORY))
from scripts.test import test_selection_plan as plan  # noqa: E402
from scripts.test import test_selection_policy as policy  # noqa: E402

VERSION_FILE = 'src/spendguard/platform/_version.py'
CHANGELOG = 'CHANGELOG.md'
PRODUCT_FILE = 'src/spendguard/product.py'
VERSION_NAMER = 'tests/test_names_version.py'
VERSION_HELPER = 'tests/_version_helper.py'
VERSION_HELPER_USER = 'tests/test_uses_version_helper.py'
CHANGELOG_READER = 'tests/test_reads_changelog.py'
RECORD_READER = 'tests/test_reads_records.py'
CATALOG_REVIEW_TEST = 'tests/test_catalog_batch_state_contract.py'
PRODUCT_TEST = 'tests/test_runs_product.py'
INCOMPLETE_TEST = 'tests/test_incomplete_record.py'
UNRELATED_TESTS = tuple(f'tests/test_unrelated_{number}.py' for number in range(20))
REVIEW_RECORDS = 'architecture/architectural_complexity_reviews/'
RECORD_DIRECTORIES = (REVIEW_RECORDS, 'architecture/architectural_complexity_records/3.11/src/',
                      'architecture/domain_context_assignments/src/', 'docs/', 'tests/fixtures/')
VERSION_TEXT = '"""Version home."""\n__version__ = "1.0.0"\n'


class ScratchSelectionRepository:
    """A repository with a published map for each commit named in ``maps``."""

    def __init__(self, root):
        self.root = Path(root)
        self.maps = {}
        self.git('init', '-q', '-b', 'main')
        existing = [directory + 'existing.json' for directory in RECORD_DIRECTORIES]
        self.suite = sorted({*policy.CORE_TEST_REASONS, VERSION_NAMER, VERSION_HELPER_USER, CHANGELOG_READER,
                             RECORD_READER, CATALOG_REVIEW_TEST, PRODUCT_TEST, INCOMPLETE_TEST, *UNRELATED_TESTS})
        self.paths = {test: [VERSION_FILE, test] for test in self.suite}
        self.paths[CHANGELOG_READER].append(CHANGELOG)
        self.paths[RECORD_READER] += existing
        self.paths[PRODUCT_TEST].append(PRODUCT_FILE)
        self.paths[VERSION_HELPER_USER].append(VERSION_HELPER)
        files = dict.fromkeys(self.suite, 'print("ok")\n')
        files.update(dict.fromkeys(existing, '{}\n'))
        files.update({VERSION_FILE: VERSION_TEXT, CHANGELOG: '# Changes\n', PRODUCT_FILE: 'VALUE = 1\n',
                      VERSION_NAMER: 'from spendguard import __version__\n',
                      VERSION_HELPER: 'import spendguard\nprint(spendguard.__version__)\n'})
        self.base = self.commit(files)

    def git(self, *arguments):
        environment = {**os.environ, 'GIT_AUTHOR_NAME': 'example', 'GIT_AUTHOR_EMAIL': 'example@example.invalid',
                       'GIT_COMMITTER_NAME': 'example', 'GIT_COMMITTER_EMAIL': 'example@example.invalid',
                       'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
        return subprocess.run(['git', *arguments], cwd=self.root, env=environment, check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, files):
        for path, text in files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)

    def commit(self, files, *, publish_map=True):
        """Commit to main, optionally as a commit whose map is already published."""
        self.write(files)
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'example')
        commit = self.git('rev-parse', 'HEAD')
        self.git('update-ref', 'refs/remotes/origin/main', commit)
        if publish_map:
            self.maps[commit] = {'commit': commit, 'dirty': False, 'tests': {
                test: {'paths': paths, 'opened_paths': [path for path in paths if path != VERSION_FILE],
                       'listed_directories': [],
                       'complete': test != INCOMPLETE_TEST} for test, paths in self.paths.items()}}
        return commit

    def select(self):
        with patch.object(plan, 'selection_download_map', side_effect=lambda _repo, commit: self.maps.get(commit)):
            return plan.get_merge_base_selection(self.root)


def assert_selected_exactly(selection, *tests):
    expected = {*policy.CORE_TEST_REASONS, INCOMPLETE_TEST, *tests}
    assert not selection['full'], selection['reason']
    assert set(selection['tests']) == expected, sorted(set(selection['tests']) ^ expected)
    assert selection['gap'] is False


def scratch_selection_case(case):
    with tempfile.TemporaryDirectory(prefix='sg-known-path-') as directory:
        case(ScratchSelectionRepository(directory))


def test_added_record_selects_only_the_tests_that_read_its_directory():
    def case(repository):
        for directory in RECORD_DIRECTORIES:
            added = directory + 'added.json'
            repository.write({added: '{}\n'})
            assert_selected_exactly(repository.select(), RECORD_READER)
            (repository.root / added).unlink()
    scratch_selection_case(case)


def test_added_catalog_review_artifacts_select_the_review_contract():
    def case(repository):
        files = {directory + 'review.json': '{}\n'
                 for directory in policy.SELECTION_DECLARED_PATH_TESTS}
        files.update({directory + 'report.md': '# Report\n'
                      for directory in policy.SELECTION_DECLARED_PATH_TESTS})
        repository.write(files)
        assert_selected_exactly(repository.select(), CATALOG_REVIEW_TEST)
        repository.commit(files)
        repository.write({path: content + 'updated\n' for path, content in files.items()})
        assert_selected_exactly(repository.select(), CATALOG_REVIEW_TEST)
    scratch_selection_case(case)


def test_version_and_changelog_change_selects_only_their_readers():
    def case(repository):
        repository.write({VERSION_FILE: VERSION_TEXT.replace('1.0.0', '1.0.1'), CHANGELOG: '# Changes\n\n1.0.1\n'})
        assert_selected_exactly(repository.select(), CHANGELOG_READER, VERSION_NAMER, VERSION_HELPER_USER)
    scratch_selection_case(case)


def test_unpublished_merge_base_map_uses_the_nearest_recorded_ancestor():
    def case(repository):
        repository.commit({PRODUCT_FILE: 'VALUE = 2\n'}, publish_map=False)
        repository.write({VERSION_FILE: VERSION_TEXT.replace('1.0.0', '1.0.1'), CHANGELOG: '# Changes\n\n1.0.1\n'})
        selection = repository.select()
        # The unrecorded main commit precedes the branch point and is not a PR change.
        assert_selected_exactly(selection, CHANGELOG_READER, VERSION_NAMER, VERSION_HELPER_USER)
        assert f'map from {repository.base}' in selection['reason'], selection['reason']
    scratch_selection_case(case)


def test_any_other_version_file_change_selects_every_test_that_loads_it():
    def case(repository):
        for text in (VERSION_TEXT + 'EXTRA = 1\n', VERSION_TEXT.replace('"1.0.0"', 'str(1)'), '__version__ = (\n'):
            repository.write({VERSION_FILE: text})
            selection = repository.select()
            assert not selection['full'] and selection['tests'] == repository.suite, selection['reason']
    scratch_selection_case(case)


def test_missing_evidence_is_a_gap_and_a_global_change_is_not():
    def case(repository):
        repository.write({'unmapped/added.json': '{}\n'})
        unmapped = repository.select()
        assert unmapped['full'] and unmapped['gap'] and 'unmapped/added.json' in unmapped['reason']
        repository.write({'tests/conftest.py': ''})
        global_change = repository.select()
        assert global_change['full'] and not global_change['gap'], global_change
        (repository.root / 'tests/conftest.py').unlink()
        repository.maps.clear()
        unrecorded = repository.select()
        assert unrecorded['full'] and unrecorded['gap'], unrecorded
        assert not plan.get_merge_base_selection(repository.root, force_full=True)['gap']
    scratch_selection_case(case)


def test_pull_request_check_fails_on_a_selection_gap():
    import yaml

    workflow = yaml.safe_load((REPOSITORY / '.github/workflows/ci.yml').read_text())
    job = workflow['jobs']['selection-evidence']
    assert workflow['jobs']['gate-plan']['outputs']['gap'] == '${{ steps.plan.outputs.gap }}'
    assert job['needs'] == 'gate-plan' and job['if'] == "github.event_name == 'pull_request'"
    [step] = job['steps']
    assert step['env'] == {'CI_SELECTION_GAP': '${{ needs.gate-plan.outputs.gap }}'}
    for gap, accepted in (('false', True), ('true', False), ('', False)):
        result = subprocess.run(['bash', '-e', '-c', step['run']], env={**os.environ, 'CI_SELECTION_GAP': gap},
                                capture_output=True, check=False)
        assert (result.returncode == 0) is accepted, (gap, result)


def test_declared_paths_match_the_repository():
    for directory in policy.SELECTION_RECORD_DIRECTORIES:
        assert any((REPOSITORY / directory).iterdir()), directory
    assert set(policy.SELECTION_RECORD_DIRECTORIES) == {
        next(prefix for prefix in policy.SELECTION_RECORD_DIRECTORIES if path.startswith(prefix))
        for path in RECORD_DIRECTORIES}
    current = (REPOSITORY / policy.SELECTION_VERSION_DECLARATION).read_text()
    from spendguard import __version__
    assert policy.only_version_value_changed(current, current.replace(json.dumps(__version__), '"0.0.0"'))


if __name__ == '__main__':
    failures = 0
    for check in (test_added_record_selects_only_the_tests_that_read_its_directory,
                  test_added_catalog_review_artifacts_select_the_review_contract,
                  test_version_and_changelog_change_selects_only_their_readers,
                  test_unpublished_merge_base_map_uses_the_nearest_recorded_ancestor,
                  test_any_other_version_file_change_selects_every_test_that_loads_it,
                  test_missing_evidence_is_a_gap_and_a_global_change_is_not,
                  test_pull_request_check_fails_on_a_selection_gap,
                  test_declared_paths_match_the_repository):
        try:
            check()
        except (AssertionError, AttributeError, KeyError) as error:
            failures += 1
            print(f'FAIL {check.__name__}: {type(error).__name__}: {str(error)[:200]}')
    if failures:
        raise SystemExit(f'{failures} known-path selection checks failed')
    print('PASS known path changes select few tests')
