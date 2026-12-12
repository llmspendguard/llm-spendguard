"""Pins for push-gate shadow dependency selection."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import shadow_test_selection  # noqa: E402


def verify_shadow_policy_pins():
    records = {
        'tests/test_a.py': {'paths': ['src/a.py'], 'units': {'src/a.py': ['f']}, 'complete': True},
        'tests/test_b.py': {'paths': ['src/a.py'], 'units': {}, 'complete': True},
        'tests/test_incomplete.py': {'paths': [], 'units': {}, 'complete': False},
    }
    suite = set(records) | {'tests/test_new.py'}
    old = {'src/a.py': 'x = 1\ndef f():\n    return 1\n'}
    new = {'src/a.py': 'x = 2\ndef f():\n    return 2\n'}
    result = shadow_test_selection.shadow_policy_selection({'tests': records}, suite, old, new, {'src/a.py'})
    assert result['conservative'] == suite
    assert result['narrow'] == suite - {'tests/test_b.py'}
    assert result['incomplete'] == {'tests/test_incomplete.py'}
    assert result['new'] == {'tests/test_new.py'}
    for changed, tree in [({'missing.txt'}, {}), ({'src/a.py'}, {'src/a.py': 'def broken('})]:
        forced = shadow_test_selection.shadow_policy_selection({'tests': records}, suite, old, tree, changed)
        assert forced['reason'] and forced['conservative'] == forced['narrow'] == suite
    forced = shadow_test_selection.shadow_policy_selection(None, suite, {}, {}, set())
    assert forced['reason'] and forced['narrow'] == suite


if __name__ == '__main__':
    verify_shadow_policy_pins()
    print('shadow selection pins passed')
