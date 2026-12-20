"""Check that a candidate dependency map retains unchanged baseline evidence."""
import argparse
import json
from pathlib import Path
import subprocess

if __package__:
    from .test_dependency_map_reader import (dependency_install_source_paths, dependency_is_reviewed_test_artifact,
                                             dependency_tracked_source_paths)
else:
    from test_dependency_map_reader import (dependency_install_source_paths, dependency_is_reviewed_test_artifact,
                                            dependency_tracked_source_paths)


def compare_dependency_map_safety(baseline, candidate, changed_paths):
    """Return all lost paths and units for tests present in both maps."""
    losses = {}
    baseline_tests = baseline['tests']
    candidate_tests = candidate['tests']
    tracked_paths = dependency_tracked_source_paths()
    for test in sorted(baseline_tests.keys() & candidate_tests.keys()):
        old, new = baseline_tests[test], candidate_tests[test]
        old_paths = dependency_install_source_paths(old['paths'], tracked_paths)
        new_paths = dependency_install_source_paths(new['paths'], tracked_paths)
        missing_paths = sorted(path for path in old_paths - new_paths - changed_paths
                               if not dependency_is_reviewed_test_artifact(path, tracked_paths))
        missing_units = {}
        for path, names in old['units'].items():
            if path not in changed_paths and not dependency_is_reviewed_test_artifact(path, tracked_paths):
                missing = sorted(set(names) - set(new['units'].get(path, [])))
                if missing:
                    missing_units[path] = missing
        if missing_paths or missing_units:
            losses[test] = {'missing_paths': missing_paths, 'missing_units': missing_units,
                            'candidate_complete': new['complete']}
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
        losses = compare_dependency_map_safety(baseline, candidate, set(changed))
        if losses:
            print(json.dumps(losses, indent=2, sort_keys=True))
            return 1
        print('Candidate retains all unchanged baseline dependencies for shared tests.')
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        parser.exit(2, f'dependency map comparison failed: {error}\n')


if __name__ == '__main__':
    raise SystemExit(dependency_map_safety_cli())
