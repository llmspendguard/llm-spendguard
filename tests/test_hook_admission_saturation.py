"""Regression coverage for measured, attributable hook admission."""
import contextlib
import io
import multiprocessing
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import Mock, patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from _private_module_time import private_module_time
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard import config, dispatch

SATURATION_POOL = 'saturation-regression-pool'
SATURATION_LIMIT = 1
SATURATION_CAPACITY = 4
SATURATION_NO_WAIT = 0.0
SATURATION_WAIT = 2.0

with tempfile.TemporaryDirectory() as admission_home, \
        patch.object(config, 'HOME', Path(admission_home)), \
        patch.object(dispatch, 'available_capacity', return_value=SATURATION_CAPACITY):
    handle = dispatch.try_admit(SATURATION_POOL, limit=SATURATION_LIMIT, wait_s=SATURATION_NO_WAIT)
    try:
        assert dispatch.try_admit(SATURATION_POOL, limit=SATURATION_LIMIT, wait_s=SATURATION_NO_WAIT) is None
        state = dispatch.admission_state()['admission'][SATURATION_POOL]
        assert state['shed_count'] == 1
        assert state['shed_rate'] > 0
        assert state['held'] == SATURATION_LIMIT
        assert state['caller_limited']
        assert state['derived_capacity'] == SATURATION_CAPACITY
        assert state['holders'][0]['pid']
    finally:
        handle.release()
    state = dispatch.admission_state()['admission'][SATURATION_POOL]
    assert state['hold_p50_s'] is not None
    assert state['hold_p90_s'] is not None
    handle = dispatch.try_admit(SATURATION_POOL, limit=SATURATION_LIMIT, wait_s=SATURATION_NO_WAIT)
    attempted = threading.Event()
    original_acquire = dispatch._acquire_xp

    def observe_saturated_attempt(*args, **kwargs):
        try:
            return original_acquire(*args, **kwargs)
        except dispatch.DispatchTimeout:
            attempted.set()
            raise

    def release_saturation_test_holder():
        assert attempted.wait(scaled_test_hang_guard_seconds())
        handle.release()
    releaser = threading.Thread(target=release_saturation_test_holder)
    successor_finished = threading.Event()
    successor_outcome = []

    def admit_saturation_successor():
        try:
            successor_outcome.append(dispatch.try_admit(
                SATURATION_POOL, limit=SATURATION_LIMIT, wait_s=SATURATION_WAIT))
        except BaseException as error:
            successor_outcome.append(error)
        finally:
            successor_finished.set()

    successor_worker = threading.Thread(target=admit_saturation_successor, daemon=True)
    with patch.object(dispatch, '_acquire_xp', side_effect=observe_saturated_attempt), \
            patch.object(dispatch, 'time', private_module_time(dispatch, monotonic=lambda: 0.0)):
        releaser.start()
        successor_worker.start()
        try:
            assert successor_finished.wait(scaled_test_hang_guard_seconds())
            assert attempted.is_set(), 'successor never observed the occupied slot'
            assert len(successor_outcome) == 1 and not isinstance(successor_outcome[0], BaseException)
            assert successor_outcome[0] is not None
            successor_outcome[0].release()
        finally:
            attempted.set()
            releaser.join(scaled_test_hang_guard_seconds())
            assert not releaser.is_alive()
            successor_worker.join(scaled_test_hang_guard_seconds())
            assert not successor_worker.is_alive()
print('PASS hook admission saturation: shed, attribution, duration, wait')

# Expired whole buckets are removed without evicting in-window events.
with tempfile.TemporaryDirectory() as admission_home, \
        patch.object(config, 'HOME', Path(admission_home)), \
        patch.object(dispatch, 'available_capacity', return_value=SATURATION_CAPACITY):
    current = time.time()
    old = current - dispatch.ADMISSION_BUCKET_RETENTION_S - dispatch.ADMISSION_BUCKET_WIDTH_S
    with patch.object(dispatch, "time", private_module_time(dispatch, time=Mock(return_value=old))):
        dispatch._admission_record(SATURATION_POOL, 'shed', {})
    for _ in range(SATURATION_CAPACITY):
        dispatch._admission_record(SATURATION_POOL, 'shed', {})
    event_dir = Path(admission_home) / 'dispatch' / 'admission_events'
    assert len(list(event_dir.rglob('*.log'))) == 2
    state = dispatch.admission_state()['admission'][SATURATION_POOL]
    assert state['shed_count'] == SATURATION_CAPACITY
    assert len(list(event_dir.rglob('*.log'))) == 1
    assert sum(event == 'shed' for _, _, event, _ in dispatch._admission_events()) == SATURATION_CAPACITY
print('PASS admission retention deletes expired buckets and preserves exact in-window counts')

# A non-directory telemetry path is an explicit failure, never an admission decision.
with tempfile.TemporaryDirectory() as admission_home, \
        patch.object(config, 'HOME', Path(admission_home)), \
        patch.object(dispatch, 'available_capacity', return_value=SATURATION_CAPACITY):
    telemetry_parent = Path(admission_home) / 'dispatch'
    telemetry_parent.mkdir()
    (telemetry_parent / 'admission_events').write_text('unavailable')
    telemetry_errors = io.StringIO()
    with contextlib.redirect_stderr(telemetry_errors):
        holder = dispatch.try_admit(SATURATION_POOL, limit=SATURATION_LIMIT, wait_s=SATURATION_NO_WAIT)
        assert holder is not None
        assert dispatch.try_admit(SATURATION_POOL, limit=SATURATION_LIMIT, wait_s=SATURATION_NO_WAIT) is None
        holder.release()
    assert 'admission' in telemetry_errors.getvalue() and 'error' in telemetry_errors.getvalue()
    state = dispatch.admission_state()['admission']
    assert 'error' in state or 'error' in state[SATURATION_POOL]
    assert state[SATURATION_POOL]['bookkeeping_errors'] >= 3
print('PASS telemetry failure preserves admission and reports bookkeeping errors')

# Independent process writers must not lose or merge records.
SATURATION_PROCESSES = 8
SATURATION_EVENTS_PER_PROCESS = 40

def saturation_concurrent_record_worker(home, barrier):
    config.HOME = Path(home)
    barrier.wait()
    for _ in range(SATURATION_EVENTS_PER_PROCESS):
        dispatch._admission_record(SATURATION_POOL, 'shed', {})

with tempfile.TemporaryDirectory() as admission_home, \
        patch.object(config, 'HOME', Path(admission_home)):
    context = multiprocessing.get_context('fork')
    barrier = context.Barrier(SATURATION_PROCESSES)
    workers = [context.Process(target=saturation_concurrent_record_worker, args=(admission_home, barrier))
               for _ in range(SATURATION_PROCESSES)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert all(worker.exitcode == 0 for worker in workers)
    expected = SATURATION_PROCESSES * SATURATION_EVENTS_PER_PROCESS
    state = dispatch.admission_state()['admission'][SATURATION_POOL]
    assert state['shed_count'] == expected
    logs = (Path(admission_home) / 'dispatch' / 'admission_events').rglob('*.log')
    assert sum(len(path.read_text().splitlines()) for path in logs) == expected
print('PASS eight concurrent processes preserve every event')
