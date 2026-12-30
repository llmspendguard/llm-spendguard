"""Measured memory and shared probe regressions with a controlled clock."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-plan-memory-probe-")

from types import SimpleNamespace
from unittest.mock import patch
from contextlib import contextmanager
import copy
import io
import inspect
import multiprocessing
import os
import statistics
import threading
import time

from spendguard.manage.token_operations import dispatch
from _runner_budget_calibration import scaled_test_hang_guard_seconds


STANDIN_GIB = 1 << 30
STANDIN_HALF_GIB_BYTES = STANDIN_GIB // 2
STANDIN_FREE_GIB = 10
STANDIN_SMALL_GIB = 1
STANDIN_LARGE_GIB = 12
STANDIN_TRUE_LIMIT = 5
STANDIN_TEST_CALLS = 240
STANDIN_CALL_INTERVAL_S = 1
STANDIN_FIRST_MINUTE_S = 60
STANDIN_MAX_LATE_REFUSAL_SHARE = 0.02
STANDIN_MEMORY_PROCESS_COUNT = 6
STANDIN_MEMORY_START_GIB = 8
STANDIN_PROCESS_WAIT_S = 5
STANDIN_PLAN_PROCESS_COUNT = 4
STANDIN_PLAN_THREADS_PER_PROCESS = 3
STANDIN_CALLS_PER_THREAD = 20
STANDIN_MAX_RETRIES = 200
STANDIN_OUTCOME_PROCESS_COUNT = 20
STANDIN_SAMPLER_COUNT = 50
STANDIN_SAMPLER_WINDOW_S = 0.5
STANDIN_LANE_NAME = "standin-plan"
STANDIN_LANE_KEY = f"lane:{STANDIN_LANE_NAME}"
STANDIN_MEASURED_PLAN_NAME = "standin-measured"
STANDIN_PEER_PLAN_NAME = "standin-peer"
STANDIN_OUTCOME_KEY = "lane:standin-outcome-cost"
STANDIN_BURST_CALLERS = 4
STANDIN_BURST_FREE_SLOTS = 2
STANDIN_BURST_FORCED_FREE_SLOTS = 1
STANDIN_BURST_TIMEOUT_S = 4
STANDIN_CLOCK_ORIGIN_S = 100
STANDIN_CLOCK_RELEASE_S = 0.5
STANDIN_OWNER_CREATED_S = 1


@contextmanager
def standin_shared_memory_clock(footprint, available):
    clock = [float(STANDIN_CLOCK_ORIGIN_S)]
    state = {}
    free = [available]

    def store_memory_state(_path, transform, **_kwargs):
        updated = transform(copy.deepcopy(state))
        state.clear()
        state.update(updated)
        return updated

    fake_process = lambda _pid: SimpleNamespace(create_time=lambda: STANDIN_OWNER_CREATED_S)
    fake_slot = lambda *_args, **_kwargs: SimpleNamespace(release=lambda: None)
    fake_time = SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0],
                                sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    with patch.object(dispatch, "time", fake_time), \
            patch.object(dispatch, "estimated_machine_program_footprint_bytes", return_value=footprint), \
            patch.object(dispatch, "_read_machine_memory_state", side_effect=lambda: copy.deepcopy(state)), \
            patch.object(dispatch, "_acquire_xp", side_effect=fake_slot), \
            patch("spendguard.store.configuration.config.update_json", side_effect=store_memory_state), \
            patch("psutil.Process", side_effect=fake_process), \
            patch("psutil.virtual_memory", side_effect=lambda: SimpleNamespace(available=free[0])):
        yield clock, state, free, fake_time


def test_estimated_footprint_waits_for_reported_memory_to_clear():
    guard = dispatch._MeasuredMachineMemoryGuard()
    with standin_shared_memory_clock((STANDIN_GIB, True), STANDIN_GIB) as (clock, state, free, fake_time):
        assert (memory_reserved := guard.reserve_machine_memory(STANDIN_BURST_TIMEOUT_S)), (('guard.reserve_machine_memory(STANDIN_BURST_TIMEOUT_S)', memory_reserved),)
        assert next(iter(state["reservations"].values()))["estimated"] is True, (('next(iter(state["reservations"].values()))["estimated"]', next(iter(state["reservations"].values()))["estimated"]), ('True', True),)
        guard._publish_machine_memory_progress(guard._held_slots.stack[-1][0], STANDIN_GIB)
        free[0] = 0
        original_sleep = fake_time.sleep
        released = [False]

        def release_reported_program(seconds):
            original_sleep(seconds)
            if clock[0] >= STANDIN_CLOCK_ORIGIN_S + STANDIN_CLOCK_RELEASE_S and not released[0]:
                released[0] = True
                guard.free_machine_memory()
                free[0] = STANDIN_GIB

        fake_time.sleep = release_reported_program
        warning = io.StringIO()
        with patch.object(dispatch.sys, "stderr", warning):
            assert (memory_reserved := guard.reserve_machine_memory(STANDIN_BURST_TIMEOUT_S)), (('guard.reserve_machine_memory(STANDIN_BURST_TIMEOUT_S)', memory_reserved),)
        assert released[0], (('released[0]', released[0]),)
        assert warning.getvalue().count("warning:") == 1, (('warning.getvalue().count("warning:")', warning.getvalue().count("warning:")), ('1', 1),)
        assert next(iter(state["reservations"].values()))["estimated"] is True, (('next(iter(state["reservations"].values()))["estimated"]', next(iter(state["reservations"].values()))["estimated"]), ('True', True),)
        guard.free_machine_memory()


def test_forced_memory_start_uses_waiter_deadlines_and_shared_pacing():
    guard = dispatch._MeasuredMachineMemoryGuard()
    with standin_shared_memory_clock((STANDIN_GIB, False), 0) as (clock, state, _free, _fake_time):
        state["reservations"] = {"running": {"expected": STANDIN_GIB, "present": STANDIN_GIB,
                                              "owner_pid": os.getpid(),
                                              "owner_created": STANDIN_OWNER_CREATED_S}}
        maximum = STANDIN_BURST_TIMEOUT_S - dispatch.DISPATCH_MEMORY_WAIT_POLL_S
        state["waiters"] = {str(index): {"until": clock[0] + maximum +
                                         dispatch.DISPATCH_MEMORY_WAIT_POLL_S,
                                         "owner_pid": os.getpid(),
                                         "owner_created": STANDIN_OWNER_CREATED_S}
                            for index in range(STANDIN_BURST_CALLERS - 1)}
        warning = io.StringIO()
        with patch.object(dispatch.sys, "stderr", warning):
            assert (memory_reserved := guard.reserve_machine_memory(STANDIN_BURST_TIMEOUT_S)), (('guard.reserve_machine_memory(STANDIN_BURST_TIMEOUT_S)', memory_reserved),)
        assert clock[0] < STANDIN_CLOCK_ORIGIN_S + maximum, (('clock[0]', clock[0]), ('STANDIN_CLOCK_ORIGIN_S + maximum', STANDIN_CLOCK_ORIGIN_S + maximum),)
        assert state["last_forced_memory_start_at"] == clock[0], (('state["last_forced_memory_start_at"]', state["last_forced_memory_start_at"]), ('clock[0]', clock[0]),)
        assert warning.getvalue().count("warning:") == 1, (('warning.getvalue().count("warning:")', warning.getvalue().count("warning:")), ('1', 1),)
        first_start = clock[0]
        second_warning = io.StringIO()
        with patch.object(dispatch, "_limit", return_value=0), \
                patch.object(dispatch.sys, "stderr", second_warning):
            assert (memory_reserved := guard.reserve_machine_memory(STANDIN_BURST_TIMEOUT_S)), (('guard.reserve_machine_memory(STANDIN_BURST_TIMEOUT_S)', memory_reserved),)
        assert clock[0] >= first_start + dispatch.DISPATCH_MEMORY_SAMPLE_INTERVAL_S, (('clock[0]', clock[0]), ('first_start + dispatch.DISPATCH_MEMORY_SAMPLE_INTERVAL_S', first_start + dispatch.DISPATCH_MEMORY_SAMPLE_INTERVAL_S),)
        assert second_warning.getvalue().count("warning:") == 1, (('second_warning.getvalue().count("warning:")', second_warning.getvalue().count("warning:")), ('1', 1),)
        guard.free_machine_memory()
        guard.free_machine_memory()


def test_crowded_waiters_shorten_pacing_to_keep_the_deadline():
    guard = dispatch._MeasuredMachineMemoryGuard()
    crowded_waiters = 1 + int(STANDIN_BURST_TIMEOUT_S / dispatch.DISPATCH_MEMORY_SAMPLE_INTERVAL_S)
    with standin_shared_memory_clock((STANDIN_GIB, False), 0) as (clock, state, _free, _fake_time):
        state["reservations"] = {"running": {"expected": STANDIN_GIB, "present": STANDIN_GIB,
                                              "owner_pid": os.getpid(),
                                              "owner_created": STANDIN_OWNER_CREATED_S}}
        state["waiters"] = {str(index): {"until": clock[0] + STANDIN_BURST_TIMEOUT_S,
                                         "owner_pid": os.getpid(),
                                         "owner_created": STANDIN_OWNER_CREATED_S}
                            for index in range(crowded_waiters - 1)}
        with patch.object(dispatch.sys, "stderr", io.StringIO()):
            assert (memory_reserved := guard.reserve_machine_memory(STANDIN_BURST_TIMEOUT_S)), (('guard.reserve_machine_memory(STANDIN_BURST_TIMEOUT_S)', memory_reserved),)
        assert clock[0] < STANDIN_CLOCK_ORIGIN_S + dispatch.DISPATCH_MEMORY_SAMPLE_INTERVAL_S, (('clock[0]', clock[0]), ('STANDIN_CLOCK_ORIGIN_S + dispatch.DISPATCH_MEMORY_SAMPLE_INTERVAL_S', STANDIN_CLOCK_ORIGIN_S + dispatch.DISPATCH_MEMORY_SAMPLE_INTERVAL_S),)
        guard.free_machine_memory()


def test_running_program_memory_is_not_counted_twice():
    guard = dispatch._MeasuredMachineMemoryGuard()
    running = [0]
    available = lambda: SimpleNamespace(available=STANDIN_FREE_GIB * STANDIN_GIB -
                                        running[0] * STANDIN_HALF_GIB_BYTES)
    with patch.object(dispatch, "_xp_off", return_value=True), \
            patch.object(dispatch, "measured_machine_program_footprint_bytes", return_value=STANDIN_HALF_GIB_BYTES), \
            patch("psutil.virtual_memory", side_effect=available):
        try:
            for _ in range(STANDIN_FREE_GIB * 2):
                assert (memory_reserved := guard.reserve_machine_memory(1)), (('guard.reserve_machine_memory(1)', memory_reserved),)
                running[0] += 1
                if hasattr(guard, "_publish_machine_memory_progress"):
                    guard._publish_machine_memory_progress(
                        guard._held_slots.stack[-1][0], STANDIN_HALF_GIB_BYTES)
        finally:
            for _ in range(running[0]):
                guard.free_machine_memory()


def test_large_past_program_does_not_block_first_new_program():
    guard = dispatch._MeasuredMachineMemoryGuard()
    with patch.object(dispatch, "_xp_off", return_value=True), \
            patch.object(dispatch, "measured_machine_program_footprint_bytes", return_value=STANDIN_LARGE_GIB * STANDIN_GIB), \
            patch("psutil.virtual_memory", return_value=SimpleNamespace(available=STANDIN_FREE_GIB * STANDIN_GIB)):
        assert (memory_reserved := guard.reserve_machine_memory(1)), (('guard.reserve_machine_memory(1)', memory_reserved),)
        guard.free_machine_memory()


def test_failed_probe_gap_grows_beyond_current_window():
    entry = {"conn": STANDIN_TRUE_LIMIT, "generation": 0, "probe_failures": 0,
             "load_counts": {}, "full_successes": 0}
    clock = [0]
    late_refusals = late_calls = 0
    with patch.object(dispatch, "_lane_window_ceiling", return_value=None):
        for _ in range(STANDIN_TEST_CALLS):
            clock[0] += STANDIN_CALL_INTERVAL_S
            if clock[0] > STANDIN_FIRST_MINUTE_S:
                late_calls += 1
            dispatch._apply_shared_success_window(entry, STANDIN_LANE_KEY, STANDIN_TRUE_LIMIT,
                                                  entry["generation"], clock[0])
            if entry["conn"] > STANDIN_TRUE_LIMIT:
                if clock[0] > STANDIN_FIRST_MINUTE_S:
                    late_refusals += 1
                dispatch._apply_shared_refusal_window(
                    entry, {str(STANDIN_TRUE_LIMIT): {"accepted": 1},
                            str(STANDIN_TRUE_LIMIT + 1): {"refused": 1}},
                    STANDIN_TRUE_LIMIT + 1, entry["generation"], clock[0])
    assert late_refusals / late_calls < STANDIN_MAX_LATE_REFUSAL_SHARE, (('late_refusals / late_calls', late_refusals / late_calls), ('STANDIN_MAX_LATE_REFUSAL_SHARE', STANDIN_MAX_LATE_REFUSAL_SHARE),)


def test_changed_limit_is_found_within_probe_wait():
    entry = {"conn": STANDIN_TRUE_LIMIT, "generation": 0, "probe_failures": 12,
             "load_counts": {}, "full_successes": 0, "ts": 1}
    max_wait = dispatch._limit("shared_probe_max_wait_s", dispatch.DISPATCH_SHARED_PROBE_MAX_WAIT_S)
    with patch.object(dispatch, "_lane_window_ceiling", return_value=None):
        for clock in range(2, max_wait + 2):
            dispatch._apply_shared_success_window(entry, STANDIN_LANE_KEY, entry["conn"],
                                                  entry["generation"], clock)
            if entry["conn"] > STANDIN_TRUE_LIMIT:
                break
        for _ in range(STANDIN_TRUE_LIMIT):
            if entry["conn"] >= STANDIN_TRUE_LIMIT * 2:
                break
            dispatch._apply_shared_success_window(entry, STANDIN_LANE_KEY, entry["conn"],
                                                  entry["generation"], clock)
        assert entry["conn"] == STANDIN_TRUE_LIMIT * 2, (('entry["conn"]', entry["conn"]), ('STANDIN_TRUE_LIMIT * 2', STANDIN_TRUE_LIMIT * 2),)
        assert clock <= max_wait + 1, (('clock', clock), ('max_wait + 1', max_wait + 1),)


def test_recent_kind_specific_sizes_and_peer_estimate():
    now = [10000.0]
    old = now[0] - dispatch.DISPATCH_MEMORY_SAMPLE_MAX_AGE_S - 1
    state = {"footprints": {STANDIN_MEASURED_PLAN_NAME: {"one-shot": [
        {"bytes": STANDIN_LARGE_GIB * STANDIN_GIB, "at": old},
        {"bytes": STANDIN_SMALL_GIB * STANDIN_GIB, "at": now[0]}],
        "agent": [{"bytes": STANDIN_LARGE_GIB * STANDIN_GIB, "at": now[0]}]}}}
    with patch.object(dispatch, "_read_machine_memory_state", return_value=state), \
            patch.object(dispatch, "time", SimpleNamespace(time=lambda: now[0])):
        assert dispatch.measured_machine_program_footprint_bytes(STANDIN_MEASURED_PLAN_NAME, "one-shot") == STANDIN_GIB, (('dispatch.measured_machine_program_footprint_bytes(STANDIN_MEASURED_PLAN_NAME, "one-shot")', dispatch.measured_machine_program_footprint_bytes(STANDIN_MEASURED_PLAN_NAME, "one-shot")), ('STANDIN_GIB', STANDIN_GIB),)
        assert dispatch.measured_machine_program_footprint_bytes(STANDIN_MEASURED_PLAN_NAME, "agent") == STANDIN_LARGE_GIB * STANDIN_GIB, (('dispatch.measured_machine_program_footprint_bytes(STANDIN_MEASURED_PLAN_NAME, "agent")', dispatch.measured_machine_program_footprint_bytes(STANDIN_MEASURED_PLAN_NAME, "agent")), ('STANDIN_LARGE_GIB * STANDIN_GIB', STANDIN_LARGE_GIB * STANDIN_GIB),)
        size, estimated = dispatch.estimated_machine_program_footprint_bytes(STANDIN_PEER_PLAN_NAME, "one-shot")
        assert estimated and size > 0, (('estimated', estimated), ('size', size), ('0', 0),)


def test_memory_wait_reason_appears_in_shared_status():
    state = {"waiters": {STANDIN_LANE_NAME: {"plan": STANDIN_LANE_NAME, "kind": "agent",
                                      "until": time.time() + STANDIN_PROCESS_WAIT_S}}}
    with patch.object(dispatch, "_read_machine_memory_state", return_value=state), \
            patch.object(dispatch, "_configured_lane_capacity", return_value=None):
        evidence = dispatch.concurrency_evidence_for(STANDIN_LANE_KEY)
    assert evidence["memory_waiting"] == 1, (('evidence["memory_waiting"]', evidence["memory_waiting"]), ('1', 1),)
    assert evidence["description"] == "waiting for machine memory", (('evidence["description"]', evidence["description"]), ('"waiting for machine memory"', "waiting for machine memory"),)


def standin_memory_child(start, release, results, running, running_lock):
    def measured_free_memory():
        with running_lock:
            count = running.value
        return SimpleNamespace(available=(STANDIN_MEMORY_START_GIB - count) * STANDIN_GIB)

    guard = dispatch._MeasuredMachineMemoryGuard()
    with patch.object(dispatch, "measured_machine_program_footprint_bytes",
                      return_value=STANDIN_SMALL_GIB * STANDIN_GIB), \
            patch("psutil.virtual_memory", side_effect=measured_free_memory):
        start.wait()
        admitted = guard.reserve_machine_memory(STANDIN_PROCESS_WAIT_S)
        if admitted:
            with running_lock:
                running.value += 1
            if hasattr(guard, "_publish_machine_memory_progress"):
                guard._publish_machine_memory_progress(
                    guard._held_slots.stack[-1][0], STANDIN_SMALL_GIB * STANDIN_GIB)
        results.put(admitted)
        release.wait(STANDIN_PROCESS_WAIT_S)
        if admitted:
            guard.free_machine_memory()
            with running_lock:
                running.value -= 1


def test_multiple_programs_fit_remaining_memory():
    context = multiprocessing.get_context("spawn")
    start, release = context.Event(), context.Event()
    results = context.Queue()
    running = context.Value("i", 0)
    running_lock = context.Lock()
    children = [context.Process(target=standin_memory_child,
                                args=(start, release, results, running, running_lock))
                for _ in range(STANDIN_MEMORY_PROCESS_COUNT)]
    try:
        for child in children:
            child.start()
        start.set()
        admitted = [results.get(timeout=STANDIN_PROCESS_WAIT_S + STANDIN_PROCESS_WAIT_S)
                    for _ in children]
        assert all(admitted), (admitted, (('all(admitted)', all(admitted)),))
    finally:
        release.set()
        for child in children:
            child.join(STANDIN_PROCESS_WAIT_S)
            assert child.exitcode == 0, (child.exitcode, (('child.exitcode', child.exitcode), ('0', 0),))


def standin_burst_memory_child(start, release, results, running, running_lock, estimated, free_slots):
    from spendguard.store.configuration import config

    def reported_free_memory():
        with running_lock:
            count = running.value
        return SimpleNamespace(available=max(0, free_slots - count) * STANDIN_GIB)

    original_update = config.update_json
    waited = [False]
    reserved_forced_at = [None]

    def record_memory_wait(path, transform, **kwargs):
        if kwargs.get("reason") == "wait-for-plan-program-memory":
            waited[0] = True
        if kwargs.get("reason") == "reserve-plan-program-memory":
            reserved_forced_at[0] = transform({}).get("last_forced_memory_start_at")
        return original_update(path, transform, **kwargs)

    guard = dispatch._MeasuredMachineMemoryGuard()
    warning = io.StringIO()
    with patch.object(dispatch, "estimated_machine_program_footprint_bytes",
                      return_value=(STANDIN_GIB, estimated)), \
            patch.object(config, "update_json", side_effect=record_memory_wait), \
            patch("psutil.virtual_memory", side_effect=reported_free_memory), \
            patch.object(dispatch.sys, "stderr", warning):
        start.wait()
        admitted = guard.reserve_machine_memory(STANDIN_BURST_TIMEOUT_S)
        if admitted:
            with running_lock:
                running.value += 1
            guard._publish_machine_memory_progress(guard._held_slots.stack[-1][0], STANDIN_GIB)
        results.put((admitted, waited[0], reserved_forced_at[0], warning.getvalue().count("warning:")))
        release.wait(STANDIN_BURST_TIMEOUT_S * STANDIN_BURST_CALLERS)
        if admitted:
            guard.free_machine_memory()
            with running_lock:
                running.value -= 1


def run_standin_burst_programs(estimated, free_slots):
    context = multiprocessing.get_context("spawn")
    start, release = context.Event(), context.Event()
    results = context.Queue()
    running, running_lock = context.Value("i", 0), context.Lock()
    children = [context.Process(target=standin_burst_memory_child,
                                args=(start, release, results, running, running_lock,
                                      estimated, free_slots)) for _ in range(STANDIN_BURST_CALLERS)]
    try:
        for child in children:
            child.start()
        start.set()
        outcome = [results.get(timeout=STANDIN_BURST_TIMEOUT_S * STANDIN_BURST_CALLERS)
                   for _ in children]
        assert all(row[0] for row in outcome), (outcome, (('all(row[0] for row in outcome)', all(row[0] for row in outcome)),))
        return outcome
    finally:
        release.set()
        for child in children:
            child.join(STANDIN_BURST_TIMEOUT_S)
            assert child.exitcode == 0, (child.exitcode, (('child.exitcode', child.exitcode), ('0', 0),))


def test_real_process_estimated_burst_waits_before_starting():
    outcome = run_standin_burst_programs(True, STANDIN_BURST_FREE_SLOTS)
    assert sum(row[1] for row in outcome) >= STANDIN_BURST_CALLERS - STANDIN_BURST_FREE_SLOTS, (('sum(row[1] for row in outcome)', sum(row[1] for row in outcome)), ('STANDIN_BURST_CALLERS - STANDIN_BURST_FREE_SLOTS', STANDIN_BURST_CALLERS - STANDIN_BURST_FREE_SLOTS),)
    assert all(row[3] == int(row[1]) for row in outcome), (outcome, (('all(row[3] == int(row[1]) for row in outcome)', all(row[3] == int(row[1]) for row in outcome)),))


def test_real_process_forced_burst_uses_shared_start_record():
    outcome = run_standin_burst_programs(False, STANDIN_BURST_FORCED_FREE_SLOTS)
    assert sum(row[1] for row in outcome) >= STANDIN_BURST_CALLERS - STANDIN_BURST_FORCED_FREE_SLOTS, (('sum(row[1] for row in outcome)', sum(row[1] for row in outcome)), ('STANDIN_BURST_CALLERS - STANDIN_BURST_FORCED_FREE_SLOTS', STANDIN_BURST_CALLERS - STANDIN_BURST_FORCED_FREE_SLOTS),)
    forced_starts = [row[2] for row in outcome if row[1]]
    assert all(stamp is not None for stamp in forced_starts), (outcome, (('all(stamp is not None for stamp in forced_starts)', all(stamp is not None for stamp in forced_starts)),))
    assert len(set(forced_starts)) == len(forced_starts), (outcome, (('len(set(forced_starts))', len(set(forced_starts))), ('len(forced_starts)', len(forced_starts)),))
    assert all(row[3] == int(row[1]) for row in outcome), (outcome, (('all(row[3] == int(row[1]) for row in outcome)', all(row[3] == int(row[1]) for row in outcome)),))


def standin_shared_plan_child(key, true_limit, active, active_lock, results, ready, first_refusal):
    accepted = refused = 0
    count_lock = threading.Lock()

    def run_calls():
        nonlocal accepted, refused
        ready.wait(timeout=scaled_test_hang_guard_seconds())
        for _ in range(STANDIN_CALLS_PER_THREAD):
            for _ in range(STANDIN_MAX_RETRIES):
                slot = dispatch._acquire_xp(key, None, STANDIN_PROCESS_WAIT_S, adaptive=True)
                with active_lock:
                    active.value += 1
                    is_refused = true_limit is not None and active.value > true_limit
                    if is_refused:
                        first_refusal.set()
                if true_limit == STANDIN_TRUE_LIMIT and not is_refused:
                    assert (refusal_observed := first_refusal.wait(scaled_test_hang_guard_seconds())), ((active.value, true_limit), (('first_refusal.wait(scaled_test_hang_guard_seconds())', refusal_observed),))
                with active_lock:
                    active.value -= 1
                dispatch._held().append((slot, None, key))
                try:
                    dispatch.record_shared_concurrency_outcome(key, refused=is_refused)
                finally:
                    dispatch._held().pop()
                    slot.release()
                with count_lock:
                    refused += int(is_refused)
                    accepted += int(not is_refused)
                if not is_refused:
                    break

    workers = [threading.Thread(target=run_calls) for _ in range(STANDIN_PLAN_THREADS_PER_PROCESS)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    results.put((accepted, refused))


def test_shared_plan_child_waits_for_all_programs_before_first_call():
    ready_entered = threading.Event()
    acquire_entered = threading.Event()
    phase_changed = threading.Event()
    release_ready = threading.Event()
    returned = []

    class ControlledReady:
        def wait(self, timeout=None):
            ready_entered.set()
            phase_changed.set()
            return release_ready.wait(timeout)

    class ControlledSlot:
        def release(self):
            pass

    def acquire_after_ready(*args, **kwargs):
        acquire_entered.set()
        phase_changed.set()
        return ControlledSlot()

    key = STANDIN_LANE_KEY
    args = [key, None, SimpleNamespace(value=0), threading.Lock(),
            SimpleNamespace(put=returned.append)]
    if "ready" in inspect.signature(standin_shared_plan_child).parameters:
        args.extend((ControlledReady(), threading.Event()))
    with patch.object(dispatch, "_acquire_xp", side_effect=acquire_after_ready), \
            patch.object(dispatch, "record_shared_concurrency_outcome"):
        child = threading.Thread(target=standin_shared_plan_child, args=tuple(args))
        child.start()
        try:
            assert (phase_observed := phase_changed.wait(scaled_test_hang_guard_seconds())), ((ready_entered.is_set(), acquire_entered.is_set()), (('phase_changed.wait(scaled_test_hang_guard_seconds())', phase_observed),))
            assert ready_entered.is_set() and not acquire_entered.is_set(), ((
                ready_entered.is_set(), acquire_entered.is_set()), (('ready_entered.is_set()', ready_entered.is_set()), ('acquire_entered.is_set()', acquire_entered.is_set()),))
        finally:
            release_ready.set()
            child.join(scaled_test_hang_guard_seconds())
        assert not child.is_alive(), (child.is_alive(), (('child.is_alive()', child.is_alive()),))
    assert returned == [(STANDIN_PLAN_THREADS_PER_PROCESS * STANDIN_CALLS_PER_THREAD, 0)], (returned, (('returned', returned), ('[(STANDIN_PLAN_THREADS_PER_PROCESS * STANDIN_CALLS_PER_THREAD, 0)]', [(STANDIN_PLAN_THREADS_PER_PROCESS * STANDIN_CALLS_PER_THREAD, 0)]),))


def test_shared_plan_trial_across_programs():
    context = multiprocessing.get_context("spawn")
    expected = STANDIN_PLAN_PROCESS_COUNT * STANDIN_PLAN_THREADS_PER_PROCESS * STANDIN_CALLS_PER_THREAD
    for true_limit in (STANDIN_TRUE_LIMIT, STANDIN_TRUE_LIMIT * 2, None):
        key = f"{STANDIN_LANE_KEY}-{true_limit}"
        dispatch.reset_connection_window(key)
        results = context.Queue()
        active = context.Value("i", 0)
        active_lock = context.Lock()
        ready = context.Barrier(STANDIN_PLAN_PROCESS_COUNT * STANDIN_PLAN_THREADS_PER_PROCESS)
        first_refusal = context.Event()
        children = [context.Process(target=standin_shared_plan_child,
                                    args=(key, true_limit, active, active_lock, results, ready, first_refusal))
                    for _ in range(STANDIN_PLAN_PROCESS_COUNT)]
        began = time.perf_counter()
        try:
            for child in children:
                child.start()
            counts = [results.get(timeout=STANDIN_PROCESS_WAIT_S * STANDIN_MAX_RETRIES)
                      for _ in children]
            assert sum(item[0] for item in counts) == expected, ((true_limit, counts), (('sum(item[0] for item in counts)', sum(item[0] for item in counts)), ('expected', expected),))
            if true_limit == STANDIN_TRUE_LIMIT:
                assert sum(item[1] for item in counts) > 0, (counts, (('sum(item[1] for item in counts)', sum(item[1] for item in counts)), ('0', 0),))
            print(f"plan trial {true_limit}: {sum(item[0] for item in counts)} accepted, "
                  f"{sum(item[1] for item in counts)} refusals, "
                  f"{time.perf_counter() - began:.2f} elapsed s")
        finally:
            for child in children:
                child.join(STANDIN_PROCESS_WAIT_S)
                assert child.exitcode == 0, (child.exitcode, (('child.exitcode', child.exitcode), ('0', 0),))


def standin_outcome_recorder(start, results, key):
    slot = SimpleNamespace(running_at_admission=STANDIN_TRUE_LIMIT, window_generation=0)
    dispatch._held().append((slot, None, key))
    start.wait()
    began = time.perf_counter()
    try:
        dispatch.record_shared_concurrency_outcome(key)
    finally:
        dispatch._held().pop()
    results.put((time.perf_counter() - began) * 1000)


def test_outcome_recording_cost_with_twenty_programs():
    context = multiprocessing.get_context("spawn")
    start, results = context.Event(), context.Queue()
    key = STANDIN_OUTCOME_KEY
    dispatch.reset_connection_window(key)
    children = [context.Process(target=standin_outcome_recorder, args=(start, results, key))
                for _ in range(STANDIN_OUTCOME_PROCESS_COUNT)]
    try:
        for child in children:
            child.start()
        start.set()
        durations = [results.get(timeout=STANDIN_PROCESS_WAIT_S * STANDIN_OUTCOME_PROCESS_COUNT)
                     for _ in children]
        print(f"outcome recording median {statistics.median(durations):.2f} ms "
              f"with {STANDIN_OUTCOME_PROCESS_COUNT} programs")
    finally:
        for child in children:
            child.join(STANDIN_PROCESS_WAIT_S)
            assert child.exitcode == 0, (child.exitcode, (('child.exitcode', child.exitcode), ('0', 0),))


def test_fifty_sampler_cpu_cost():
    guard = dispatch._MeasuredMachineMemoryGuard()
    reservations = []
    started = time.process_time()
    try:
        for _ in range(STANDIN_SAMPLER_COUNT):
            assert (memory_reserved := guard.reserve_machine_memory(STANDIN_PROCESS_WAIT_S)), (('guard.reserve_machine_memory(STANDIN_PROCESS_WAIT_S)', memory_reserved),)
            reservations.append(guard.take_machine_memory_reservation(SimpleNamespace(pid=os.getpid())))
        threading.Event().wait(STANDIN_SAMPLER_WINDOW_S)
    finally:
        for reservation in reservations:
            guard.release_detached_machine_memory_reservation(reservation)
    print(f"{STANDIN_SAMPLER_COUNT} samplers used {time.process_time() - started:.3f} CPU s "
          f"over {STANDIN_SAMPLER_WINDOW_S:.1f} elapsed s plus setup")


if __name__ == "__main__":
    failures = []
    for test_case in (test_running_program_memory_is_not_counted_twice,
                      test_large_past_program_does_not_block_first_new_program,
                      test_estimated_footprint_waits_for_reported_memory_to_clear,
                      test_forced_memory_start_uses_waiter_deadlines_and_shared_pacing,
                      test_crowded_waiters_shorten_pacing_to_keep_the_deadline,
                      test_failed_probe_gap_grows_beyond_current_window,
                      test_changed_limit_is_found_within_probe_wait,
                      test_recent_kind_specific_sizes_and_peer_estimate,
                      test_memory_wait_reason_appears_in_shared_status,
                      test_multiple_programs_fit_remaining_memory,
                      test_real_process_estimated_burst_waits_before_starting,
                      test_real_process_forced_burst_uses_shared_start_record,
                      test_shared_plan_child_waits_for_all_programs_before_first_call,
                      test_shared_plan_trial_across_programs,
                      test_outcome_recording_cost_with_twenty_programs,
                      test_fifty_sampler_cpu_cost):
        try:
            test_case()
        except Exception as error:
            failures.append(f"{test_case.__name__}: {type(error).__name__}: {error}")
    assert not failures, (failures, [])
