"""The health MCP operation must return labelled partial data by its overall deadline."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-mcp-health-deadline-partial-")
import ast
import os
import subprocess
import sys
import tempfile
import threading

os.environ.setdefault('SPENDGUARD_HOME', tempfile.mkdtemp(prefix='sg-mcp-deadline-'))
os.environ.setdefault('SPENDGUARD_TEST_ISOLATED', '1')
os.environ.setdefault('SPENDGUARD_NO_AUTOINSTALL', '1')

from spendguard import mcp_server, reliability  # noqa: E402

TEST_DEADLINE_S = 0.15
EVENT_WAIT_S = 5.0

saved_sweep = reliability.sweep
saved_deadline = getattr(reliability, 'HEALTH_OVERALL_DEADLINE_S', None)
finished = threading.Event()
release_probe = threading.Event()


def delayed_sweep(**_kwargs):
    release_probe.wait(EVENT_WAIT_S)
    finished.set()
    return {'lanes': {}, 'metered': {}}


try:
    reliability.sweep = delayed_sweep
    reliability.HEALTH_OVERALL_DEADLINE_S = TEST_DEADLINE_S
    operation = mcp_server.capability_health_operation
    if '--pre-fix' in sys.argv:
        original = subprocess.check_output(['git', 'show', 'HEAD:src/spendguard/interface/mcp_server.py'], text=True)
        tree = ast.parse(original)
        original_function = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                                 and n.name == 'capability_health_operation')
        scope = dict(vars(mcp_server))
        exec(compile(ast.Module(body=[original_function], type_ignores=[]), '<pre-fix>', 'exec'), scope)
        operation = scope['capability_health_operation']
    result = operation({'run': False, 'remediate': False})
    passed = not finished.is_set() and result.get('partial') is True and result.get('outcome') == 'UNREVIEWED'
    print(f"{'PASS' if passed else 'FAIL'} MCP deadline and partial result: "
          f"partial={result.get('partial')!r}")
    release_probe.set()
    finished.wait(EVENT_WAIT_S)
finally:
    reliability.sweep = saved_sweep
    if saved_deadline is None:
        del reliability.HEALTH_OVERALL_DEADLINE_S
    else:
        reliability.HEALTH_OVERALL_DEADLINE_S = saved_deadline

sys.exit(0 if passed else 1)
