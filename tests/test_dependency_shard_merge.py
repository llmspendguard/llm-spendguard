"""Dependency shard aggregation refuses incomplete or contradictory evidence."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix='sg-test-dependency-shard-merge-')

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.test.dependency_shard_aggregation import DependencyShardMergeError, merge_dependency_shard_maps  # noqa: E402


def test_dependency_shard_merge_complete_and_fail_closed():
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        timings = root / 'timings.json'
        timings.write_text(json.dumps({'schema_version': 1, 'shard_count': 2,
                                      'durations': {'a': 1, 'b': 1}}))
        prefix, name = 'part', 'map.json'
        paths = [root / f'{prefix}-{index}' / name for index in range(2)]
        for path in paths:
            path.parent.mkdir()
        def write(index, tests, commit='commit'):
            paths[index].write_text(json.dumps({'commit': commit, 'dirty': False, 'tests': tests}))
        write(0, {'z': {'paths': ['z']}})
        try:
            merge_dependency_shard_maps(timings, root, prefix, name)
            raise AssertionError('missing shard accepted')
        except DependencyShardMergeError as error:
            assert 'missing dependency shard: 1' in str(error)
        write(1, {'a': {'paths': ['a']}})
        merged = merge_dependency_shard_maps(timings, root, prefix, name)
        assert list(merged['tests']) == ['a', 'z']
        assert merged == {'commit': 'commit', 'dirty': False,
                          'tests': {'a': {'paths': ['a']}, 'z': {'paths': ['z']}}}
        write(1, {'z': {}}, commit='other')
        try:
            merge_dependency_shard_maps(timings, root, prefix, name)
            raise AssertionError('different metadata accepted')
        except DependencyShardMergeError as error:
            assert 'metadata mismatch' in str(error)
        write(1, {'z': {}})
        try:
            merge_dependency_shard_maps(timings, root, prefix, name)
            raise AssertionError('duplicate test accepted')
        except DependencyShardMergeError as error:
            assert 'duplicate dependency tests' in str(error)


if __name__ == '__main__':
    test_dependency_shard_merge_complete_and_fail_closed()
