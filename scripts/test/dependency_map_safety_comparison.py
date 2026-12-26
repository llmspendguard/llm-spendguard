"""Check that a candidate dependency map retains unchanged baseline evidence."""
import argparse
import json
from pathlib import Path
import subprocess

if __package__:
    from .test_dependency_map_reader import (dependency_install_source_paths, dependency_is_reviewed_test_artifact,
                                             dependency_tracked_source_paths)
    from .test_selection_plan import selection_test_inventory
else:
    from test_dependency_map_reader import (dependency_install_source_paths, dependency_is_reviewed_test_artifact,
                                            dependency_tracked_source_paths)
    from test_selection_plan import selection_test_inventory


def compare_dependency_map_safety(baseline, candidate, changed_paths, candidate_inventory):
    """Return missing existing tests and lost evidence for shared tests."""
    baseline_tests = baseline['tests']
    candidate_tests = candidate['tests']
    missing_tests = baseline_tests.keys() - candidate_tests.keys()
    losses = {test: {'missing_test': True} for test in sorted(missing_tests & set(candidate_inventory))}
    tracked_paths = dependency_tracked_source_paths()
    for test in sorted(baseline_tests.keys() & candidate_tests.keys()):
        old, new = baseline_tests[test], candidate_tests[test]
        old_paths = dependency_install_source_paths(old['paths'], tracked_paths)
        new_paths = dependency_install_source_paths(new['paths'], tracked_paths)
        missing_paths = sorted(path for path in old_paths - new_paths - changed_paths
                               if not dependency_is_reviewed_test_artifact(path, tracked_paths))
        missing_directories = sorted(
            path for path in set(old.get('listed_directories', ())) - set(new.get('listed_directories', ()))
            if not dependency_is_reviewed_test_artifact(path, tracked_paths))
        missing_units = {}
        for path, names in old['units'].items():
            if path not in changed_paths and not dependency_is_reviewed_test_artifact(path, tracked_paths):
                missing = sorted(set(names) - set(new['units'].get(path, [])))
                if missing:
                    missing_units[path] = missing
        if missing_paths or missing_units or missing_directories:
            losses[test] = {'missing_paths': missing_paths, 'missing_units': missing_units,
                            'candidate_complete': new['complete']}
            if missing_directories:
                losses[test]['missing_directories'] = missing_directories
    return losses


def dependency_map_safety_cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline', type=Path)
    parser.add_argument('candidate', type=Path)
    args = parser.parse_args(argv)
    try:
        baseline = json.loads(args.baseline.read_text())
        candidate = json.loads(args.candidate.read_text())
        if baseline['dirty'] or candidate['dirty']:
            raise ValueError('dirty maps cannot establish changed-source exemptions')
        changed = subprocess.run(['git', 'diff', '--no-renames', '--name-only', '-z',
                                  baseline['commit'], candidate['commit'], '--'],
                                 check=True, capture_output=True).stdout.decode().split('\0')
        tree = subprocess.run(['git', 'ls-tree', '-r', '--name-only', '-z', candidate['commit']],
                              check=True, capture_output=True).stdout.decode().split('\0')
        inventory = selection_test_inventory(tree)
        losses = compare_dependency_map_safety(baseline, candidate, set(changed), inventory)
        new_tests = sorted(candidate['tests'].keys() - baseline['tests'].keys())
        if new_tests:
            print(json.dumps({'new_tests': new_tests}, indent=2))
        if losses:
            print(json.dumps(losses, indent=2, sort_keys=True))
            return 1
        print('Candidate retains all existing baseline tests and unchanged dependencies for shared tests.')
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        parser.exit(2, f'dependency map comparison failed: {error}\n')


if __name__ == '__main__':
    raise SystemExit(dependency_map_safety_cli())
