"""Regression guards for the shared chaos tier and clean interpreter check."""
from pathlib import Path
import json
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import chunked_suite, prepush_ci_parity_gate  # noqa: E402


def verify_prepush_rejects_startup_hook():
    with TemporaryDirectory() as directory:
        class ProbeResult:
            stdout = json.dumps([directory])
        with patch.object(prepush_ci_parity_gate.subprocess, 'run', return_value=ProbeResult()):
            prepush_ci_parity_gate.verify_prepush_hook_absence(sys.executable)
            hook = Path(directory) / prepush_ci_parity_gate.PREPUSH_HOOK_NAMES[0]
            hook.write_text('# fixture')
            try:
                prepush_ci_parity_gate.verify_prepush_hook_absence(sys.executable)
            except RuntimeError as error:
                assert str(hook) in str(error)
            else:
                raise AssertionError('startup hook was accepted')


def verify_chunked_chaos_stage_is_invoked():
    import inspect
    assert 'run_chunked_chaos_stage(runner_budget_scale)' in inspect.getsource(chunked_suite.main)


if __name__ == '__main__':
    verify_prepush_rejects_startup_hook()
    verify_chunked_chaos_stage_is_invoked()
    print('PASS pre-push clean interpreter and chaos stage guards')
