"""Contract for reading dependency evidence without choosing a test policy."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-test-dependency-map-reader-')
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPOSITORY_ROOT))

from scripts.test.test_dependency_map_reader import (  # noqa: E402
    dependency_evidence_for_test,
    intersecting_dependency_evidence,
)

TEST_FIRST = "tests/first.py"
TEST_SECOND = "tests/second.py"
TEST_MISSING = "tests/missing.py"
SOURCE_FIRST = "src/first.py"
SOURCE_SHARED = "src/shared.py"
SOURCE_UNKNOWN = "src/unknown.py"


def check_dependency_map_reader_contract():
    evidence = {"tests": {
        TEST_FIRST: {"paths": [SOURCE_FIRST, SOURCE_SHARED], "complete": True, "reasons": []},
        TEST_SECOND: {"paths": [SOURCE_SHARED], "complete": False, "reasons": ["child did not exit"]},
    }}
    assert dependency_evidence_for_test(evidence, TEST_FIRST) == ({SOURCE_FIRST, SOURCE_SHARED}, True)
    assert dependency_evidence_for_test(evidence, TEST_MISSING) == (set(), False)
    assert intersecting_dependency_evidence(evidence, {SOURCE_FIRST, SOURCE_UNKNOWN}) == (
        {TEST_FIRST}, {TEST_SECOND}, {SOURCE_UNKNOWN: {'incomplete_tests': {TEST_SECOND},
                                                      'non_python_launches': False}})


if __name__ == "__main__":
    check_dependency_map_reader_contract()
    print("dependency map reader contract: PASS")


def check_scoped_execution_and_change_evidence():
    from scripts.test.test_dependency_map_reader import (
        execution_units_for_lines, function_change_evidence as evidence_for_changes,
    )

    def flattened_change_evidence(*args):
        selected, incomplete, unobserved, unparseable = evidence_for_changes(*args)
        assert not unparseable
        units = {(path, unit) for path, info in unobserved.items() for unit in info['units']}
        return selected, incomplete, units

    old = 'VALUE = 1\ndef called():\n    return 1\ndef unused():\n    return 2\nclass Group:\n    def method(self):\n        def nested():\n            return 3\n        return nested()\n'
    assert execution_units_for_lines(old, {1, 3, 9, 10}) == {
        '<module>', 'called', 'Group.method', 'Group.method.nested'}
    evidence = {'tests': {
        TEST_FIRST: {'paths': [SOURCE_SHARED], 'complete': True,
                     'units': {SOURCE_SHARED: ['<module>', 'called', 'Group.method.nested']}},
        TEST_SECOND: {'paths': [SOURCE_SHARED], 'complete': True,
                      'units': {SOURCE_SHARED: ['<module>']}},
        TEST_MISSING: {'paths': [], 'complete': False, 'units': {}},
    }}
    tree = {SOURCE_SHARED: old}
    def changed(new):
        return flattened_change_evidence(evidence, tree, {SOURCE_SHARED: new}, {SOURCE_SHARED})
    assert changed(old.replace('return 1', 'return 4')) == (
        {TEST_FIRST}, {TEST_MISSING}, set())
    assert changed(old.replace('return 2', 'return 4')) == (
        set(), {TEST_MISSING}, {(SOURCE_SHARED, 'unused')})
    assert changed(old.replace('VALUE = 1', 'VALUE = 4')) == (
        {TEST_FIRST, TEST_SECOND}, {TEST_MISSING}, set())
    assert changed(old.replace('def called():\n    return 1\n', '')) == (
        {TEST_FIRST, TEST_SECOND}, {TEST_MISSING}, set())
    rename_selected, _, rename_unexecuted = changed(old.replace('called', 'renamed'))
    assert TEST_FIRST in rename_selected
    assert (SOURCE_SHARED, 'renamed') in rename_unexecuted
    assert (SOURCE_SHARED, 'called') not in rename_unexecuted
    assert changed(old.replace('return 3', 'return 4'))[0] == {TEST_FIRST}
    evidence['tests'][TEST_MISSING]['complete'] = True
    del evidence['tests'][TEST_MISSING]['units']
    assert TEST_MISSING in changed(old)[1]
    evidence['tests'][TEST_SECOND]['paths'].append('data/settings.json')
    assert flattened_change_evidence(evidence, {}, {}, {'data/settings.json'}) == (
        {TEST_SECOND}, {TEST_MISSING}, set())
    assert execution_units_for_lines('@decorate\ndef one(): return 1\n', {1, 2}) == {'<module>'}


if __name__ == '__main__':
    check_scoped_execution_and_change_evidence()


def check_reviewed_scope_and_unobserved_contract():
    from scripts.test.test_dependency_map_reader import execution_units_for_lines, function_change_evidence

    source = ('def outer():\n    def inner(): pass\n'
              '    class Nested:\n        def method(self): pass\n'
              '    return inner\n')
    assert execution_units_for_lines(source, {2}) == {'outer'}
    assert execution_units_for_lines(source, {3}) == {'outer'}
    assert execution_units_for_lines(source, {4}) == {'outer.Nested'}
    decorated = 'def outer():\n    @decorate\n    def inner(\n        value=make_value(),\n    ):\n        return value\n'
    assert execution_units_for_lines(decorated, {2, 3, 4, 5}) == {'outer'}
    assert 'no recorded evidence; not evidence of no dependency' in intersecting_dependency_evidence.__doc__
    assert 'no recorded evidence; not evidence of no dependency' in function_change_evidence.__doc__
    evidence = {'tests': {TEST_FIRST: {'paths': [], 'complete': False, 'units': {},
                                      'non_python_launches': 1}}}
    _, _, unobserved = intersecting_dependency_evidence(evidence, {SOURCE_UNKNOWN})
    assert unobserved[SOURCE_UNKNOWN] == {'incomplete_tests': {TEST_FIRST}, 'non_python_launches': True}
    _, _, unobserved, unparseable = function_change_evidence(
        evidence, {SOURCE_SHARED: source}, {SOURCE_SHARED: 'def broken('}, {SOURCE_SHARED})
    assert unparseable == [SOURCE_SHARED]
    assert {'<module>', 'outer', 'outer.inner', 'outer.Nested', 'outer.Nested.method'} <= unobserved[SOURCE_SHARED]['units']
    _, _, _, unparseable = function_change_evidence(
        evidence, {SOURCE_SHARED: 'def broken('}, {SOURCE_SHARED: source}, {SOURCE_SHARED})
    assert unparseable == [SOURCE_SHARED]


if __name__ == '__main__':
    check_reviewed_scope_and_unobserved_contract()
