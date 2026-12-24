"""The gate decides from both legs before bounded shadow measurement."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-shadow-observation-budget-pins-')
import fcntl
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import prepush_ci_parity_gate as gate, shadow_test_selection as shadow  # noqa: E402

BUDGET = 0.3


def verify_deadline_enforcer_publishes_timeout():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        parent = os.getpid()
        read_fd, write_fd = os.pipe()
        append = shadow.shadow_append_observation

        def parent_only_append(*args, **kwargs):
            if os.getpid() != parent:
                os.read(read_fd, 1)
            return append(*args, **kwargs)

        def blocked_observer(*args):
            os.read(read_fd, 1)

        try:
            with (patch.object(gate, 'prepush_observe_results', side_effect=blocked_observer),
                  patch.object(shadow, 'shadow_append_observation', side_effect=parent_only_append),
                  patch.object(shadow, 'shadow_state_directory', return_value=root),
                  patch.dict(os.environ, {gate.PREPUSH_SHADOW_BUDGET_ENV: str(BUDGET)}),
                  redirect_stdout(io.StringIO())):
                gate.prepush_bounded_observation([], 'deadline-enforcer-test')
            records = [json.loads(line) for line in (root / shadow.SHADOW_LOG_NAME).read_text().splitlines()]
            assert len(records) == 1 and records[0]['error'] == 'shadow observation timed out'
        finally:
            os.close(write_fd)
            os.close(read_fd)


def verify_deadline_record_respects_published_results():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        run_id = 'completed-observation-test'
        with patch.object(shadow, 'shadow_state_directory', return_value=root):
            for mode in shadow.SHADOW_MODES:
                shadow.shadow_append_observation(root, {'run_id': run_id, 'mode': mode})
            gate.prepush_record_observation_timeout(run_id, None, shadow.SHADOW_MODES)
            records = [json.loads(line) for line in (root / shadow.SHADOW_LOG_NAME).read_text().splitlines()]
            assert [item['mode'] for item in records] == list(shadow.SHADOW_MODES)
            run_id = 'interrupted-observation-test'
            gate.prepush_record_observation_timeout(run_id, None, shadow.SHADOW_MODES)
            gate.prepush_record_observation_timeout(run_id, None, shadow.SHADOW_MODES)
            records = [json.loads(line) for line in (root / shadow.SHADOW_LOG_NAME).read_text().splitlines()]
            assert sum(item['run_id'] == run_id for item in records) == 1


def verify_shadow_log_is_complete_when_writer_locks():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        log = root / shadow.SHADOW_LOG_NAME
        original_flock = fcntl.flock
        inspected = []

        def inspect_locked_publication(stream, operation):
            result = original_flock(stream, operation)
            if operation & fcntl.LOCK_EX:
                inspected.append(True)
                if log.exists():
                    for line in log.read_text().splitlines():
                        json.loads(line)
                    assert log.stat().st_size > 0
            return result

        with patch.object(fcntl, 'flock', side_effect=inspect_locked_publication):
            shadow.shadow_append_observation(root, {'mode': 'observation'})
            shadow.shadow_append_observation(root, {'mode': 'second'})
        assert len(inspected) == 2
        assert [json.loads(line) for line in log.read_text().splitlines()] == [
            {'mode': 'observation'}, {'mode': 'second'}]


@patch.dict(os.environ, {'SPENDGUARD_TEST_SHADOW_DISABLED': ''})
def verify_gate_observation_budget():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        marker = root / 'legs'
        output = io.StringIO()
        entered = root / 'observation-entered'
        read_fd, write_fd = os.pipe()
        def leg(label, python, env):
            with marker.open('a') as stream:
                stream.write(label + '\n')
            Path(env['SPENDGUARD_TEST_SHADOW_RESULT']).write_text(json.dumps({'failing_files': [label]}))
            return 1 if label == shadow.SHADOW_MODES[0] else 0
        def slow(*args, **kwargs):
            assert len(marker.read_text().splitlines()) == 1
            entered.touch()
            os.read(read_fd, 1)
        with (patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)),
              patch.object(gate, 'prepare_prepush_armed_development_interpreter', return_value=Path(sys.executable)),
              patch.object(gate, 'run_prepush_suite_leg', side_effect=leg),
              patch.object(shadow, 'shadow_observe_leg', side_effect=slow),
              patch.object(shadow, 'shadow_state_directory', return_value=root),
              patch.dict(os.environ, {gate.PREPUSH_SHADOW_BUDGET_ENV: str(BUDGET)}, clear=False),
              redirect_stdout(output)):
            status = gate.prepush_parity_main()
        assert status == 1 and entered.exists()
        os.close(write_fd)
        os.close(read_fd)
        assert len(marker.read_text().splitlines()) == 1
        assert output.getvalue().index('[gate] FAIL') < output.getvalue().index('shadow observation timed out')
        assert json.loads((root / shadow.SHADOW_LOG_NAME).read_text())['error'] == 'shadow observation timed out'
        summary = io.StringIO()
        with patch.object(shadow, 'shadow_state_directory', return_value=root), redirect_stdout(summary):
            shadow.shadow_print_summary()
        assert 'shadow observation timed out' in summary.getvalue()
        assert '0 pushes, 0 legs' in summary.getvalue()


@patch.dict(os.environ, {'SPENDGUARD_TEST_SHADOW_DISABLED': ''})
def verify_gate_observation_lock_timeout():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        output = io.StringIO()
        def leg(label, python, env):
            Path(env['SPENDGUARD_TEST_SHADOW_RESULT']).write_text(json.dumps({'failing_files': []}))
            return 0
        with (root / shadow.SHADOW_LOG_LOCK_NAME).open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with (patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)),
                  patch.object(gate, 'prepare_prepush_armed_development_interpreter', return_value=Path(sys.executable)),
                  patch.object(gate, 'run_prepush_suite_leg', side_effect=leg),
                  patch.object(shadow, 'shadow_state_directory', return_value=root),
                  patch.dict(os.environ, {gate.PREPUSH_SHADOW_BUDGET_ENV: str(BUDGET)}, clear=False),
                  redirect_stdout(output)):
                assert gate.prepush_parity_main() == 0
                assert gate.prepush_parity_main() == 0
            summary = io.StringIO()
            with patch.object(shadow, 'shadow_state_directory', return_value=root), redirect_stdout(summary):
                shadow.shadow_print_summary()
            assert summary.getvalue().count('shadow observation timed out') == 2
        assert 'shadow observation timed out' in output.getvalue()


@patch.dict(os.environ, {'SPENDGUARD_TEST_SHADOW_DISABLED': ''})
def verify_failed_first_leg_observed_after_verdict():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        def leg(label, python, env):
            Path(env['SPENDGUARD_TEST_SHADOW_RESULT']).write_text(json.dumps({'failing_files': [label]}))
            return int(label == shadow.SHADOW_MODES[0])
        with (patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)),
              patch.object(gate, 'prepare_prepush_armed_development_interpreter', return_value=Path(sys.executable)),
              patch.object(gate, 'run_prepush_suite_leg', side_effect=leg),
              patch.object(shadow, 'shadow_state_directory', return_value=root),
              redirect_stdout(io.StringIO())):
            assert gate.prepush_parity_main() == 1
        records = [json.loads(line) for line in (root / shadow.SHADOW_LOG_NAME).read_text().splitlines()]
        assert [record['mode'] for record in records] == [shadow.SHADOW_MODES[0]]
        assert records[0]['failing_files'] == [shadow.SHADOW_MODES[0]]


@patch.dict(os.environ, {'SPENDGUARD_TEST_SHADOW_DISABLED': ''})
def verify_missing_leg_progress_records_named_reason():
    """A leg that exited before the runner's first progress write gets a named reason and a record."""
    import time
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        missing = root / 'clean.json'
        run_id = 'missing-leg-progress-test'
        output = io.StringIO()
        with (patch.object(shadow, 'shadow_state_directory', return_value=root),
              redirect_stdout(output)):
            gate.prepush_observe_results([(shadow.SHADOW_MODES[0], missing)], run_id,
                                         time.monotonic() + 30)
        lines = output.getvalue().splitlines()
        assert len(lines) == 1, lines
        assert lines[0] == (f'[shadow {shadow.SHADOW_MODES[0]}] no leg progress file at {missing} '
                            f'(the leg exited before reporting)')
        assert 'FileNotFoundError' not in output.getvalue()
        records = [json.loads(line) for line in (root / shadow.SHADOW_LOG_NAME).read_text().splitlines()]
        assert len(records) == 1, records
        assert records[0]['run_id'] == run_id
        assert records[0]['mode'] == shadow.SHADOW_DIAGNOSTIC_MODE
        assert 'no leg progress file' in records[0]['error']
        # A second observation of the same missing leg does not duplicate the diagnostic.
        with (patch.object(shadow, 'shadow_state_directory', return_value=root),
              redirect_stdout(io.StringIO())):
            gate.prepush_observe_results([(shadow.SHADOW_MODES[0], missing)], run_id,
                                         time.monotonic() + 30)
        records = [json.loads(line) for line in (root / shadow.SHADOW_LOG_NAME).read_text().splitlines()]
        assert len(records) == 1, records


@patch.dict(os.environ, {'SPENDGUARD_TEST_SHADOW_DISABLED': ''})
def verify_observation_interrupt_preserves_verdict():
    with (patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)),
          patch.object(gate, 'prepare_prepush_armed_development_interpreter', return_value=Path(sys.executable)),
          patch.object(gate, 'run_prepush_suite_leg', side_effect=[0, 0]),
          patch.object(gate, 'prepush_bounded_observation', side_effect=KeyboardInterrupt),
          redirect_stdout(io.StringIO())):
        assert gate.prepush_parity_main() == 0


if __name__ == '__main__':
    verify_deadline_enforcer_publishes_timeout()
    verify_deadline_record_respects_published_results()
    verify_shadow_log_is_complete_when_writer_locks()
    verify_gate_observation_budget()
    verify_gate_observation_lock_timeout()
    verify_failed_first_leg_observed_after_verdict()
    verify_missing_leg_progress_records_named_reason()
    verify_observation_interrupt_preserves_verdict()
    print('shadow observation budget pins passed')
