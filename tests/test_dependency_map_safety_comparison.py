"""A candidate map must retain every unchanged baseline dependency."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix='sg-map-safety-')

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.test.dependency_map_safety_comparison import compare_dependency_map_safety  # noqa: E402


def test_dependency_map_safety_reports_losses_and_exempts_changed_sources():
    baseline = {'tests': {'test': {'paths': ['a.py', 'b.py'],
                                   'units': {'a.py': ['one', 'two'], 'b.py': ['old']},
                                   'complete': True},
                          'removed': {'paths': ['gone'], 'units': {}, 'complete': True}}}
    candidate = {'tests': {'test': {'paths': ['a.py'], 'units': {'a.py': ['one']}, 'complete': True},
                           'added': {'paths': [], 'units': {}, 'complete': True}}}
    assert compare_dependency_map_safety(baseline, candidate, set()) == {
        'test': {'missing_paths': ['b.py'], 'missing_units': {'a.py': ['two'], 'b.py': ['old']},
                 'candidate_complete': True}}
    assert compare_dependency_map_safety(baseline, candidate, {'a.py', 'b.py'}) == {}
    candidate['tests']['test']['complete'] = False
    assert not compare_dependency_map_safety(baseline, candidate, set())['test']['candidate_complete']


if __name__ == '__main__':
    test_dependency_map_safety_reports_losses_and_exempts_changed_sources()
