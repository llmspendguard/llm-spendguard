"""Build a fail-safe test plan from the branch point and its nearest published map."""
import argparse
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile

try:
    from .test_selection_policy import choose_test_selection
    from .regenerate_gate_durations import gate_duration_recent_median
except ImportError:
    from test_selection_policy import choose_test_selection
    from regenerate_gate_durations import gate_duration_recent_median

SELECTION_MAIN_REF = 'origin/main'
SELECTION_WORKFLOW = 'ci.yml'
SELECTION_ARTIFACT_PREFIX = 'test-dependencies-'
SELECTION_MAP_FILENAME = 'dependency-map.json'
# A main run publishes its map only when it finishes, so the newest main commits
# may have none yet. Look this many first-parent commits back for a finished one.
SELECTION_MAP_ANCESTOR_LIMIT = 12
SELECTION_TEST_DIRECTORY = 'tests'
SELECTION_RUNNER_FILENAME = 'test_runner.py'


def selection_git(repo, *args):
    return subprocess.check_output(['git', *args], cwd=repo, text=True).strip()


def selection_test_inventory(paths):
    return sorted(path for path in paths if path.startswith(SELECTION_TEST_DIRECTORY + '/test_')
                  and path.endswith('.py') and '/' not in path[len(SELECTION_TEST_DIRECTORY) + 1:]
                  and Path(path).name != SELECTION_RUNNER_FILENAME)


def selection_download_map(repo, base):
    """Find a successful main push run and download its immutable map artifact."""
    runs = json.loads(subprocess.check_output([
        'gh', 'run', 'list', '--workflow', SELECTION_WORKFLOW, '--commit', base,
        '--json', 'databaseId,headSha,event,status,conclusion', '--limit', '100',
    ], cwd=repo, text=True))
    for run in runs:
        if (run['headSha'] != base or run['event'] != 'push' or run['status'] != 'completed'
                or run['conclusion'] != 'success'):
            continue
        with tempfile.TemporaryDirectory(prefix='selection-map-') as directory:
            result = subprocess.run(['gh', 'run', 'download', str(run['databaseId']), '--name',
                                     SELECTION_ARTIFACT_PREFIX + base, '--dir', directory],
                                    cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode == 0:
                return json.loads((Path(directory) / SELECTION_MAP_FILENAME).read_text())
    return None


def selection_nearest_recorded_map(repo, base):
    """Return ``(commit, map)`` for the merge base or its nearest recorded main ancestor.

    The map may predate the branch point; selection still compares changes from
    the branch point, while the main branch's complete run covers intervening commits.
    """
    commits = selection_git(repo, 'rev-list', '--first-parent', f'--max-count={SELECTION_MAP_ANCESTOR_LIMIT}', base)
    for commit in dict.fromkeys((base, *commits.splitlines())):
        dependency_map = selection_download_map(repo, commit)
        if dependency_map is not None:
            return commit, dependency_map
    return base, None


def selection_source_readers(repo, commit):
    """Return readers for a file's text at the branch point and in the working tree."""
    def read_branch_point(path):
        try:
            return selection_git(repo, 'show', f'{commit}:{path}')
        except (subprocess.SubprocessError, UnicodeError):
            return None

    def read_current(path):
        try:
            return (repo / path).read_text()
        except (OSError, UnicodeError):
            return None

    return read_branch_point, read_current


def get_merge_base_selection(repo, force_full=False, observed_durations=None):
    """Select changes since the branch point using its nearest published main map."""
    repo = Path(repo)
    suite = selection_test_inventory(str(path.relative_to(repo)) for path in (repo / SELECTION_TEST_DIRECTORY).glob('test_*.py'))
    try:
        base = selection_git(repo, 'merge-base', 'HEAD', SELECTION_MAIN_REF)
        try:
            recorded, dependency_map = ((base, None) if force_full and observed_durations is None
                                        else selection_nearest_recorded_map(repo, base))
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            if not force_full:
                raise
            recorded, dependency_map = base, None
        if observed_durations is not None and dependency_map:
            observed_durations.update(dependency_map.get("durations", {}))
        base_suite = selection_test_inventory(selection_git(repo, 'ls-tree', '-r', '--name-only', recorded, '--', SELECTION_TEST_DIRECTORY).splitlines())
        changes = {}
        for line in selection_git(repo, 'diff', '--name-status', '--no-renames', base, '--').splitlines():
            status, path = line.split('\t', 1)
            changes[path] = status
        for path in selection_git(repo, 'ls-files', '--others', '--exclude-standard').splitlines():
            changes[path] = 'A'
        read_branch_point, read_current = selection_source_readers(repo, base)
        selection = choose_test_selection(dependency_map, suite, changes, recorded, base_suite=base_suite,
                                          force_full=force_full, read_branch_point=read_branch_point,
                                          read_current=read_current)
        map_commit = recorded if dependency_map is not None else 'unavailable'
        selection['reason'] += f'; changed since {base}; map from {map_commit}'
        return selection
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        return {'tests': suite, 'reason': f'merge-base or dependency artifact unavailable: {error}; '
                'changed since unavailable; map from unavailable', 'full': True, 'gap': True}


def selection_plan_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output')
    parser.add_argument('--verify-map')
    parser.add_argument('--force-full', action='store_true')
    parser.add_argument('--timings')
    parser.add_argument('--timings-output')
    args = parser.parse_args()
    repo = Path.cwd()
    if args.verify_map:
        recorded = json.loads(Path(args.verify_map).read_text())
        inventory = selection_test_inventory(str(path.relative_to(repo)) for path in (repo / SELECTION_TEST_DIRECTORY).glob('test_*.py'))
        if (recorded.get('commit') != selection_git(repo, 'rev-parse', 'HEAD') or recorded.get('dirty') is not False
                or set(recorded.get('tests', {})) != set(inventory)):
            parser.error('recorded map is dirty, incomplete, or from a different commit')
        return
    if not args.output or not args.timings or not args.timings_output:
        parser.error('planning requires --output, --timings, and --timings-output')
    observations = {}
    plan = get_merge_base_selection(repo, force_full=args.force_full, observed_durations=observations)
    Path(args.output).write_text(json.dumps(plan, sort_keys=True) + '\n')
    timings = json.loads(Path(args.timings).read_text())
    try:
        # The nearest published map contains one run, so each case's recent median currently has one sample.
        replacements = {node: gate_duration_recent_median(list(enumerate(samples)))
                        for node, samples in observations.items()}
        if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
               for value in replacements.values()):
            raise ValueError('invalid published duration')
        timings['durations'].update(replacements)
    except (TypeError, ValueError, KeyError):
        replacements = {}
    if not replacements:
        print('CI durations unavailable; using committed timings')
    if not plan['full']:
        selected_names = {Path(path).name for path in plan['tests']}
        marker = '::test_script['
        timings['durations'] = {node: seconds for node, seconds in timings['durations'].items()
                                if marker not in node or node.split(marker, 1)[1][:-1] in selected_names}
        timings['shard_count'] = 1
    Path(args.timings_output).write_text(json.dumps(timings, sort_keys=True) + '\n')
    total = len(selection_test_inventory(str(path.relative_to(repo)) for path in (repo / SELECTION_TEST_DIRECTORY).glob('test_*.py')))
    message = f"selected {len(plan['tests'])} of {total} tests; reason {plan['reason']}"
    print(message)
    if plan['gap']:
        print(f"::error title=Test selection fell back to the full suite::{plan['reason']}")
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as summary:
            summary.write(message + '\n')


if __name__ == '__main__':
    selection_plan_cli()
