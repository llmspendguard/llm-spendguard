"""The gate decides from both legs before bounded shadow measurement."""
import fcntl
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import prepush_ci_parity_gate as gate, shadow_test_selection as shadow  # noqa: E402

BUDGET = 0.3
MARGIN = 2.0
SLOW_OBSERVATION = BUDGET + MARGIN + 1


def verify_gate_observation_budget():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        marker = root / 'legs'
        output = io.StringIO()
        def leg(label, python, env):
            with marker.open('a') as stream:
                stream.write(label + '\n')
            Path(env['SPENDGUARD_TEST_SHADOW_RESULT']).write_text(json.dumps({'failing_files': [label]}))
            return 1 if label == shadow.SHADOW_MODES[0] else 0
        def slow(*args, **kwargs):
            assert len(marker.read_text().splitlines()) == len(shadow.SHADOW_MODES)
            time.sleep(SLOW_OBSERVATION)
        with (patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)),
              patch.object(gate, 'run_prepush_suite_leg', side_effect=leg),
              patch.object(shadow, 'shadow_observe_leg', side_effect=slow),
              patch.object(shadow, 'shadow_state_directory', return_value=root),
              patch.dict(os.environ, {gate.PREPUSH_SHADOW_BUDGET_ENV: str(BUDGET)}, clear=False),
              redirect_stdout(output)):
            started = time.monotonic()
            status = gate.prepush_parity_main()
            elapsed = time.monotonic() - started
        assert status == 1 and elapsed < BUDGET + MARGIN
        assert len(marker.read_text().splitlines()) == len(shadow.SHADOW_MODES)
        assert output.getvalue().index('[gate] FAIL') < output.getvalue().index('shadow observation timed out')
        assert json.loads((root / shadow.SHADOW_LOG_NAME).read_text())['error'] == 'shadow observation timed out'
        summary = io.StringIO()
        with patch.object(shadow, 'shadow_state_directory', return_value=root), redirect_stdout(summary):
            shadow.shadow_print_summary()
        assert 'shadow observation timed out' in summary.getvalue()
        assert '0 pushes, 0 legs' in summary.getvalue()


def verify_gate_observation_lock_timeout():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        output = io.StringIO()
        def leg(label, python, env):
            Path(env['SPENDGUARD_TEST_SHADOW_RESULT']).write_text(json.dumps({'failing_files': []}))
            return 0
        with (root / shadow.SHADOW_LOG_NAME).open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with (patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)),
                  patch.object(gate, 'run_prepush_suite_leg', side_effect=leg),
                  patch.object(shadow, 'shadow_state_directory', return_value=root),
                  patch.dict(os.environ, {gate.PREPUSH_SHADOW_BUDGET_ENV: str(BUDGET)}, clear=False),
                  redirect_stdout(output)):
                assert gate.prepush_parity_main() == 0
        assert 'shadow observation timed out' in output.getvalue()


def verify_failed_first_leg_observed_after_verdict():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        def leg(label, python, env):
            Path(env['SPENDGUARD_TEST_SHADOW_RESULT']).write_text(json.dumps({'failing_files': [label]}))
            return int(label == shadow.SHADOW_MODES[0])
        with (patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)),
              patch.object(gate, 'run_prepush_suite_leg', side_effect=leg),
              patch.object(shadow, 'shadow_state_directory', return_value=root),
              redirect_stdout(io.StringIO())):
            assert gate.prepush_parity_main() == 1
        records = [json.loads(line) for line in (root / shadow.SHADOW_LOG_NAME).read_text().splitlines()]
        assert [record['mode'] for record in records] == list(shadow.SHADOW_MODES)
        assert records[0]['failing_files'] == [shadow.SHADOW_MODES[0]]


def verify_observation_interrupt_preserves_verdict():
    with (patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)),
          patch.object(gate, 'run_prepush_suite_leg', side_effect=[0, 0]),
          patch.object(gate, 'prepush_bounded_observation', side_effect=KeyboardInterrupt),
          redirect_stdout(io.StringIO())):
        assert gate.prepush_parity_main() == 0


if __name__ == '__main__':
    verify_gate_observation_budget()
    verify_gate_observation_lock_timeout()
    verify_failed_first_leg_observed_after_verdict()
    verify_observation_interrupt_preserves_verdict()
    print('shadow observation budget pins passed')
