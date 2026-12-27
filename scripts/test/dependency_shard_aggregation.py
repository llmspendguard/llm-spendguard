"""Merge complete dependency evidence from the CI test matrix."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests'))
from _gate_shard_plan import gate_shard_workflow_matrix, read_gate_shard_manifest, read_gate_shard_junit  # noqa: E402


class DependencyShardMergeError(RuntimeError):
    """A shard's dependency evidence is absent or inconsistent."""


def merge_dependency_shard_maps(timings, artifacts, prefix, map_name):
    metadata = None
    records = {}
    for index in gate_shard_workflow_matrix(read_gate_shard_manifest(timings)):
        path = artifacts / f'{prefix}-{index}' / map_name
        if not path.is_file():
            raise DependencyShardMergeError(f'missing dependency shard: {index} ({path})')
        try:
            partial = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            raise DependencyShardMergeError(f'invalid dependency shard: {index}') from error
        if not isinstance(partial, dict) or not isinstance(partial.get('tests'), dict):
            raise DependencyShardMergeError(f'invalid dependency shard schema: {index}')
        shard_metadata = {key: value for key, value in partial.items() if key != 'tests'}
        if metadata is None:
            metadata = shard_metadata
        elif metadata != shard_metadata:
            raise DependencyShardMergeError(f'dependency shard metadata mismatch: {index}')
        overlap = records.keys() & partial['tests'].keys()
        if overlap:
            raise DependencyShardMergeError(f'duplicate dependency tests in shard {index}: {sorted(overlap)}')
        records.update(partial['tests'])
    return {**metadata, 'tests': dict(sorted(records.items()))}


def dependency_shard_merge_cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--timings', type=Path, required=True)
    parser.add_argument('--artifacts', type=Path, required=True)
    parser.add_argument('--prefix', required=True)
    parser.add_argument('--map-name', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--reports', type=Path)
    parser.add_argument('--report-pattern')
    args = parser.parse_args(argv)
    try:
        merged = merge_dependency_shard_maps(args.timings, args.artifacts, args.prefix, args.map_name)
        if args.reports and args.report_pattern:
            durations = {}
            for index in gate_shard_workflow_matrix(read_gate_shard_manifest(args.timings)):
                matches = list(args.reports.glob(args.report_pattern.format(index=index)))
                if len(matches) != 1:
                    raise DependencyShardMergeError(f"expected one case report for shard {index}")
                for nodeid, seconds in read_gate_shard_junit(matches[0]).items():
                    durations.setdefault(nodeid, []).append(seconds)
            merged['durations'] = durations
        args.output.write_text(json.dumps(merged, indent=2, sort_keys=True) + '\n')
    except (DependencyShardMergeError, OSError, ValueError) as error:
        parser.exit(status=1, message=f'dependency shard merge failed: {error}\n')


if __name__ == '__main__':
    dependency_shard_merge_cli()
