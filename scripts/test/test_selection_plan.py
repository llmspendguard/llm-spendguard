"""Build a fail-safe test plan from the exact merge-base dependency artifact."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

try:
    from .test_selection_policy import choose_test_selection
except ImportError:
    from test_selection_policy import choose_test_selection

SELECTION_MAIN_REF = 'origin/main'
SELECTION_WORKFLOW = 'ci.yml'
SELECTION_ARTIFACT_PREFIX = 'test-dependencies-'
SELECTION_MAP_FILENAME = 'dependency-map.json'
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


def get_merge_base_selection(repo, force_full=False):
    """Select against origin/main; unavailable evidence always selects the full inventory."""
    repo = Path(repo)
    suite = selection_test_inventory(str(path.relative_to(repo)) for path in (repo / SELECTION_TEST_DIRECTORY).glob('test_*.py'))
    try:
        base = selection_git(repo, 'merge-base', 'HEAD', SELECTION_MAIN_REF)
        base_suite = selection_test_inventory(selection_git(repo, 'ls-tree', '-r', '--name-only', base, '--', SELECTION_TEST_DIRECTORY).splitlines())
        changes = {}
        for line in selection_git(repo, 'diff', '--name-status', '--no-renames', base, '--').splitlines():
            status, path = line.split('\t', 1)
            changes[path] = status
        for path in selection_git(repo, 'ls-files', '--others', '--exclude-standard').splitlines():
            changes[path] = 'A'
        dependency_map = None if force_full else selection_download_map(repo, base)
        return choose_test_selection(dependency_map, suite, changes, base, base_suite=base_suite, force_full=force_full)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        return {'tests': suite, 'reason': f'merge-base or dependency artifact unavailable: {error}', 'full': True}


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
    plan = get_merge_base_selection(repo, force_full=args.force_full)
    Path(args.output).write_text(json.dumps(plan, sort_keys=True) + '\n')
    timings = json.loads(Path(args.timings).read_text())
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
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as summary:
            summary.write(message + '\n')


if __name__ == '__main__':
    selection_plan_cli()
