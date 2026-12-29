"""Measured memory and shared probe regressions with a controlled clock."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-plan-memory-probe-")

from types import SimpleNamespace
from unittest.mock import patch
import multiprocessing
import os
import statistics
import threading
import time

from spendguard.manage.token_operations import dispatch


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
STANDIN_FAKE_CALL_S = 0.02
STANDIN_MAX_RETRIES = 200
STANDIN_OUTCOME_PROCESS_COUNT = 20
STANDIN_SAMPLER_COUNT = 50
STANDIN_SAMPLER_WINDOW_S = 0.5
STANDIN_LANE_NAME = "standin-plan"
STANDIN_LANE_KEY = f"lane:{STANDIN_LANE_NAME}"
STANDIN_MEASURED_PLAN_NAME = "standin-measured"
STANDIN_PEER_PLAN_NAME = "standin-peer"
STANDIN_OUTCOME_KEY = "lane:standin-outcome-cost"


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
                assert guard.reserve_machine_memory(1)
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
        assert guard.reserve_machine_memory(1)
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
    assert late_refusals / late_calls < STANDIN_MAX_LATE_REFUSAL_SHARE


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
        assert entry["conn"] == STANDIN_TRUE_LIMIT * 2
        assert clock <= max_wait + 1


def test_recent_kind_specific_sizes_and_peer_estimate():
    now = [10000.0]
    old = now[0] - dispatch.DISPATCH_MEMORY_SAMPLE_MAX_AGE_S - 1
    state = {"footprints": {STANDIN_MEASURED_PLAN_NAME: {"one-shot": [
        {"bytes": STANDIN_LARGE_GIB * STANDIN_GIB, "at": old},
        {"bytes": STANDIN_SMALL_GIB * STANDIN_GIB, "at": now[0]}],
        "agent": [{"bytes": STANDIN_LARGE_GIB * STANDIN_GIB, "at": now[0]}]}}}
    with patch.object(dispatch, "_read_machine_memory_state", return_value=state), \
            patch.object(dispatch, "time", SimpleNamespace(time=lambda: now[0])):
        assert dispatch.measured_machine_program_footprint_bytes(STANDIN_MEASURED_PLAN_NAME, "one-shot") == STANDIN_GIB
        assert dispatch.measured_machine_program_footprint_bytes(STANDIN_MEASURED_PLAN_NAME, "agent") == STANDIN_LARGE_GIB * STANDIN_GIB
        size, estimated = dispatch.estimated_machine_program_footprint_bytes(STANDIN_PEER_PLAN_NAME, "one-shot")
        assert estimated and size > 0


def test_memory_wait_reason_appears_in_shared_status():
    state = {"waiters": {STANDIN_LANE_NAME: {"plan": STANDIN_LANE_NAME, "kind": "agent",
                                      "until": time.time() + STANDIN_PROCESS_WAIT_S}}}
    with patch.object(dispatch, "_read_machine_memory_state", return_value=state), \
            patch.object(dispatch, "_configured_lane_capacity", return_value=None):
        evidence = dispatch.concurrency_evidence_for(STANDIN_LANE_KEY)
    assert evidence["memory_waiting"] == 1
    assert evidence["description"] == "waiting for machine memory"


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
        assert all(admitted), admitted
    finally:
        release.set()
        for child in children:
            child.join(STANDIN_PROCESS_WAIT_S)
            assert child.exitcode == 0, child.exitcode


def standin_shared_plan_child(key, true_limit, active, active_lock, results):
    accepted = refused = 0
    count_lock = threading.Lock()

    def run_calls():
        nonlocal accepted, refused
        for _ in range(STANDIN_CALLS_PER_THREAD):
            for _ in range(STANDIN_MAX_RETRIES):
                slot = dispatch._acquire_xp(key, None, STANDIN_PROCESS_WAIT_S, adaptive=True)
                with active_lock:
                    active.value += 1
                    is_refused = true_limit is not None and active.value > true_limit
                threading.Event().wait(STANDIN_FAKE_CALL_S)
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


def test_shared_plan_trial_across_programs():
    context = multiprocessing.get_context("spawn")
    expected = STANDIN_PLAN_PROCESS_COUNT * STANDIN_PLAN_THREADS_PER_PROCESS * STANDIN_CALLS_PER_THREAD
    for true_limit in (STANDIN_TRUE_LIMIT, STANDIN_TRUE_LIMIT * 2, None):
        key = f"{STANDIN_LANE_KEY}-{true_limit}"
        dispatch.reset_connection_window(key)
        results = context.Queue()
        active = context.Value("i", 0)
        active_lock = context.Lock()
        children = [context.Process(target=standin_shared_plan_child,
                                    args=(key, true_limit, active, active_lock, results))
                    for _ in range(STANDIN_PLAN_PROCESS_COUNT)]
        began = time.perf_counter()
        try:
            for child in children:
                child.start()
            counts = [results.get(timeout=STANDIN_PROCESS_WAIT_S * STANDIN_MAX_RETRIES)
                      for _ in children]
            assert sum(item[0] for item in counts) == expected, (true_limit, counts)
            if true_limit == STANDIN_TRUE_LIMIT:
                assert sum(item[1] for item in counts) > 0, counts
            print(f"plan trial {true_limit}: {sum(item[0] for item in counts)} accepted, "
                  f"{sum(item[1] for item in counts)} refusals, "
                  f"{time.perf_counter() - began:.2f} elapsed s")
        finally:
            for child in children:
                child.join(STANDIN_PROCESS_WAIT_S)
                assert child.exitcode == 0, child.exitcode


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
            assert child.exitcode == 0, child.exitcode


def test_fifty_sampler_cpu_cost():
    guard = dispatch._MeasuredMachineMemoryGuard()
    reservations = []
    started = time.process_time()
    try:
        for _ in range(STANDIN_SAMPLER_COUNT):
            assert guard.reserve_machine_memory(STANDIN_PROCESS_WAIT_S)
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
                      test_failed_probe_gap_grows_beyond_current_window,
                      test_changed_limit_is_found_within_probe_wait,
                      test_recent_kind_specific_sizes_and_peer_estimate,
                      test_memory_wait_reason_appears_in_shared_status,
                      test_multiple_programs_fit_remaining_memory,
                      test_shared_plan_trial_across_programs,
                      test_outcome_recording_cost_with_twenty_programs,
                      test_fifty_sampler_cpu_cost):
        try:
            test_case()
        except Exception as error:
            failures.append(f"{test_case.__name__}: {type(error).__name__}: {error}")
    assert not failures, failures
