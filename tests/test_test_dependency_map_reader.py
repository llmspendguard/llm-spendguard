"""Contract for reading dependency evidence without choosing a test policy."""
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
        {TEST_FIRST}, {TEST_SECOND}, {SOURCE_UNKNOWN})


if __name__ == "__main__":
    check_dependency_map_reader_contract()
    print("dependency map reader contract: PASS")


def check_scoped_execution_and_change_evidence():
    from scripts.test.test_dependency_map_reader import (
        execution_units_for_lines, function_change_evidence,
    )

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
        return function_change_evidence(evidence, tree, {SOURCE_SHARED: new}, {SOURCE_SHARED})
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
    assert function_change_evidence(evidence, {}, {}, {'data/settings.json'}) == (
        {TEST_SECOND}, {TEST_MISSING}, set())
    assert execution_units_for_lines('@decorate\ndef one(): return 1\n', {1, 2}) == {
        '<module>', 'one'}


if __name__ == '__main__':
    check_scoped_execution_and_change_evidence()
