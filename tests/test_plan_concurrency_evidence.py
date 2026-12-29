"""Concurrency admission follows observations and explicit choices, never a preset plan cap."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-plan-concurrency-evidence-")

import os
import io
import json
import subprocess
import sys
import threading
import urllib.error
import psutil
from unittest.mock import patch
from types import SimpleNamespace

from spendguard.manage.token_operations import dispatch, kimi_daemon, lane_recovery, process_group_reaper
from spendguard.generate.execution import zai_exec


STANDIN_LANE = "standin-plan"
STANDIN_VENDOR = "standin-metered"
USER_CAP = 4
STANDIN_TRUE_LIMIT = 5
STANDIN_CHANGED_LIMIT = 10
STANDIN_METERED_LIMIT = 12
STANDIN_CLOCK_START = 100.0
STANDIN_ALLOWANCE_RESET = 105.0
STANDIN_DEADLINE = 110.0
STANDIN_PROCESS_JOIN_S = 10.0
STANDIN_LOCAL_ADMISSION_DEADLINE_S = 0.1
STANDIN_AVAILABLE_MEMORY_UNITS = 12
STANDIN_PROGRAM_MEMORY_UNITS = 3
STANDIN_LOW_MEMORY_UNITS = 2
STANDIN_MEMORY_SLOTS = 4
STANDIN_EXHAUSTED_MEMORY_WAIT_S = 0.01
STANDIN_SUSTAINED_ROUNDS = 30
STANDIN_STEADY_ROUNDS = 15
STANDIN_MAX_REFUSALS_PER_ACCEPTED = 0.1
STANDIN_SHARED_HOLDER = (
    "import sys; from spendguard.manage.token_operations import dispatch; "
    "slot = dispatch._acquire_xp(sys.argv[1], None, float('inf'), adaptive=True); "
    "print(slot.running_at_admission, flush=True); input(); slot.release()"
)


def _record_standin_result(key, running, refused=False):
    generation = dispatch.learned_limits(key).get("generation", 0)
    slot = SimpleNamespace(running_at_admission=running, window_generation=generation)
    dispatch._held().append((slot, None, key))
    try:
        dispatch.record_shared_concurrency_outcome(key, refused=refused)
    finally:
        dispatch._held().pop()


def _prove_standin_window(key, true_limit):
    dispatch.reset_connection_window(key)
    for running in range(1, true_limit + 1):
        _record_standin_result(key, running)
    _record_standin_result(key, true_limit + 1, refused=True)
    evidence = dispatch.concurrency_evidence_for(key)
    assert evidence["limit"] == true_limit
    assert evidence["refusals"] == 1
    assert evidence["accepted_calls"] == true_limit


def test_standin_vendor_limits_are_learned_from_load():
    _prove_standin_window("lane:standin-limited", STANDIN_TRUE_LIMIT)
    _prove_standin_window("vendor:standin-metered-limited", STANDIN_METERED_LIMIT)
    dispatch.reset_connection_window("lane:standin-unlimited")
    for running in range(1, STANDIN_CHANGED_LIMIT + 1):
        _record_standin_result("lane:standin-unlimited", running)
    assert dispatch.concurrency_evidence_for("lane:standin-unlimited")["limit"] is None


def test_standin_vendor_sustains_real_admission_at_true_limits():
    for true_limit in (STANDIN_TRUE_LIMIT, STANDIN_METERED_LIMIT, None):
        key = f"vendor:standin-sustained-{true_limit}"
        dispatch.reset_connection_window(key)
        offer = true_limit + 1 if true_limit is not None else STANDIN_METERED_LIMIT
        pending = []
        accepted = refused = 0
        active_by_round = []
        with patch.object(dispatch, "_xp_off", return_value=False):
            for round_index in range(STANDIN_SUSTAINED_ROUNDS):
                pending.extend(range(round_index * offer, (round_index + 1) * offer))
                admitted = []
                for call_id in pending[:offer]:
                    try:
                        slot = dispatch._acquire_xp(key, None, 0.0, adaptive=True)
                    except dispatch.DispatchTimeout:
                        break
                    admitted.append((call_id, slot))
                active_by_round.append(len(admitted))
                for call_id, slot in admitted:
                    was_refused = true_limit is not None and slot.running_at_admission > true_limit
                    dispatch._held().append((slot, None, key))
                    try:
                        dispatch.record_shared_concurrency_outcome(key, refused=was_refused)
                    finally:
                        dispatch._held().pop()
                        slot.release()
                    if was_refused:
                        refused += 1
                    else:
                        accepted += 1
                        pending.remove(call_id)
            while pending:
                progressed = False
                for call_id in list(pending):
                    slot = dispatch._acquire_xp(key, None, 0.0, adaptive=True)
                    try:
                        dispatch._held().append((slot, None, key))
                        dispatch.record_shared_concurrency_outcome(key)
                    finally:
                        dispatch._held().pop()
                        slot.release()
                    accepted += 1
                    pending.remove(call_id)
                    progressed = True
                    if true_limit is not None and accepted % true_limit == 0:
                        break
                assert progressed
        assert accepted == offer * STANDIN_SUSTAINED_ROUNDS
        if true_limit is None:
            assert all(active == offer for active in active_by_round)
            assert dispatch.concurrency_evidence_for(key)["limit"] is None
        else:
            assert all(active >= true_limit - 1 for active in active_by_round[-STANDIN_STEADY_ROUNDS:])
            assert refused <= accepted * STANDIN_MAX_REFUSALS_PER_ACCEPTED
            assert dispatch.concurrency_evidence_for(key)["limit"] in (true_limit, true_limit + 1)


def test_standin_window_changes_and_ignores_old_burst():
    key = "lane:standin-changing"
    _prove_standin_window(key, STANDIN_TRUE_LIMIT)
    stale_generation = dispatch.learned_limits(key)["generation"]
    for _ in range(STANDIN_CHANGED_LIMIT * 2):
        current = dispatch.concurrency_evidence_for(key)["limit"]
        _record_standin_result(key, current)
    assert dispatch.concurrency_evidence_for(key)["limit"] >= STANDIN_CHANGED_LIMIT
    slot = SimpleNamespace(running_at_admission=STANDIN_CHANGED_LIMIT + 1,
                           window_generation=stale_generation)
    dispatch._held().append((slot, None, key))
    try:
        dispatch.record_shared_concurrency_outcome(key, refused=True)
    finally:
        dispatch._held().pop()
    assert dispatch.concurrency_evidence_for(key)["limit"] >= STANDIN_CHANGED_LIMIT
    _record_standin_result(key, STANDIN_TRUE_LIMIT)
    _record_standin_result(key, STANDIN_TRUE_LIMIT + 1, refused=True)
    assert dispatch.concurrency_evidence_for(key)["limit"] == STANDIN_TRUE_LIMIT


def test_unrelated_refusals_do_not_lower_window():
    key = "vendor:standin-unrelated-refusals"
    dispatch.reset_connection_window(key)
    for running in range(1, STANDIN_TRUE_LIMIT + 1):
        _record_standin_result(key, running)
        _record_standin_result(key, running, refused=True)
    assert dispatch.concurrency_evidence_for(key)["limit"] is None


def test_fast_refusal_is_learned_when_slower_acceptance_arrives():
    key = "lane:standin-fast-refusal"
    dispatch.reset_connection_window(key)
    _record_standin_result(key, STANDIN_TRUE_LIMIT + 1, refused=True)
    assert dispatch.concurrency_evidence_for(key)["limit"] is None
    _record_standin_result(key, 1)
    assert dispatch.concurrency_evidence_for(key)["limit"] == STANDIN_TRUE_LIMIT


def test_shared_slots_admit_the_observed_capacity():
    key = "lane:standin-observed-slots"
    dispatch.reset_connection_window(key)
    slots = []
    with patch.object(dispatch, "_xp_off", return_value=False):
        try:
            for running in range(1, STANDIN_TRUE_LIMIT + 2):
                slot = dispatch._acquire_xp(key, None, 1, adaptive=True)
                slots.append(slot)
                assert slot.running_at_admission == running
            refused = slots.pop()
            dispatch._held().append((refused, None, key))
            try:
                dispatch.record_shared_concurrency_outcome(key, refused=True)
            finally:
                dispatch._held().pop()
                refused.release()
            first = slots.pop(0)
            dispatch._held().append((first, None, key))
            try:
                dispatch.record_shared_concurrency_outcome(key)
            finally:
                dispatch._held().pop()
                first.release()
            assert dispatch.concurrency_evidence_for(key)["limit"] == STANDIN_TRUE_LIMIT
            directory = dispatch._xp_dir(key)
            admitted, occupied, limit = dispatch._claim_observed_shared_slot(key, None, directory, 1)
            assert admitted is not None and occupied == STANDIN_TRUE_LIMIT - 1 and limit == STANDIN_TRUE_LIMIT
            slots.append(admitted)
            overflow, occupied, limit = dispatch._claim_observed_shared_slot(key, None, directory, 1)
            assert overflow is not None and occupied == limit == STANDIN_TRUE_LIMIT
            slots.append(overflow)
            blocked, occupied, limit = dispatch._claim_observed_shared_slot(key, None, directory, 1)
            assert blocked is None and occupied == STANDIN_TRUE_LIMIT + 1 and limit == STANDIN_TRUE_LIMIT
        finally:
            for slot in slots:
                slot.release()


def test_waiting_call_probes_above_a_learned_limit_before_deadline():
    key = "lane:standin-opened-capacity"
    _prove_standin_window(key, STANDIN_TRUE_LIMIT)
    slots = []
    with patch.object(dispatch, "_xp_off", return_value=False):
        try:
            for _ in range(STANDIN_TRUE_LIMIT):
                slots.append(dispatch._acquire_xp(key, None, 1, adaptive=True))
            probe = dispatch._acquire_xp(key, None, 0, adaptive=True)
            slots.append(probe)
            assert probe.running_at_admission == STANDIN_TRUE_LIMIT + 1
            dispatch._held().append((probe, None, key))
            try:
                dispatch.record_shared_concurrency_outcome(key)
            finally:
                dispatch._held().pop()
            assert dispatch.concurrency_evidence_for(key)["limit"] == STANDIN_TRUE_LIMIT + 1
        finally:
            for slot in slots:
                slot.release()


def test_local_lane_gate_does_not_prevent_shared_upward_probe():
    governor = dispatch.Governor()
    key = "lane:standin-local-probe"
    states = []
    with patch.object(dispatch, "_configured_lane_capacity", return_value=STANDIN_METERED_LIMIT), \
            patch.object(dispatch, "_lane_window_current", return_value=STANDIN_TRUE_LIMIT):
        try:
            for _ in range(STANDIN_TRUE_LIMIT + 1):
                states.append(governor._lane_transition_admit(
                    key, None, STANDIN_LOCAL_ADMISSION_DEADLINE_S))
            assert states[-1][1] == STANDIN_TRUE_LIMIT + 1
        finally:
            for state in states:
                governor._lane_transition_release(state, None)


def test_shared_upward_probe_stays_below_persons_ceiling():
    key = "lane:standin-user-ceiling-probe"
    _prove_standin_window(key, STANDIN_TRUE_LIMIT)
    slots = []
    with patch.object(dispatch, "_xp_off", return_value=False), \
            patch.object(dispatch, "_lane_window_ceiling", return_value=STANDIN_METERED_LIMIT):
        try:
            for _ in range(STANDIN_TRUE_LIMIT + 1):
                slots.append(dispatch._acquire_xp(key, STANDIN_METERED_LIMIT, 1, adaptive=True))
            assert slots[-1].running_at_admission == STANDIN_TRUE_LIMIT + 1
        finally:
            for slot in slots:
                slot.release()


def test_separate_programs_share_the_same_observed_admission():
    key = "lane:standin-separate-programs"
    dispatch.reset_connection_window(key)
    child = subprocess.Popen([sys.executable, "-c", STANDIN_SHARED_HOLDER, key],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "1"
        with patch.object(dispatch, "_xp_off", return_value=False):
            slot = dispatch._acquire_xp(key, None, 1, adaptive=True)
        try:
            assert slot.running_at_admission == 2
        finally:
            slot.release()
    finally:
        child.stdin.write("\n")
        child.stdin.flush()
        child.stdin.close()
        child.wait(timeout=STANDIN_PROCESS_JOIN_S)
    assert child.returncode == 0, child.stderr.read()


def test_measured_memory_admission_uses_footprint():
    assert dispatch.measured_machine_admission_capacity(
        STANDIN_AVAILABLE_MEMORY_UNITS, STANDIN_PROGRAM_MEMORY_UNITS) == STANDIN_MEMORY_SLOTS
    assert dispatch.measured_machine_admission_capacity(STANDIN_AVAILABLE_MEMORY_UNITS, None) is None
    assert dispatch.measured_machine_admission_capacity(
        STANDIN_LOW_MEMORY_UNITS, STANDIN_PROGRAM_MEMORY_UNITS) == 0


def test_memory_guard_starts_program_after_bounded_memory_wait():
    guard = dispatch._MeasuredMachineMemoryGuard()
    held = 0
    with patch.object(dispatch, "_xp_off", return_value=True), \
            patch.object(dispatch, "measured_machine_program_footprint_bytes",
                         return_value=STANDIN_PROGRAM_MEMORY_UNITS), \
            patch.object(dispatch, "record_machine_program_footprint_bytes"), \
            patch.object(psutil, "virtual_memory",
                         return_value=SimpleNamespace(available=STANDIN_AVAILABLE_MEMORY_UNITS)):
        try:
            for _ in range(STANDIN_MEMORY_SLOTS):
                assert guard.reserve_machine_memory(1)
                held += 1
            assert guard.reserve_machine_memory(STANDIN_EXHAUSTED_MEMORY_WAIT_S)
            held += 1
            assert guard._local_held == held
        finally:
            for _ in range(held):
                guard.free_machine_memory()
    assert guard._local_held == 0


def test_unobserved_plan_has_no_concurrency_limit():
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("SPENDGUARD_DISPATCH_LANE_CONCURRENCY", None)
        os.environ.pop("SPENDGUARD_DISPATCH_LANE_CONCURRENCY_STANDIN_PLAN", None)
        key, limit, _, is_lane = dispatch.Governor()._key_and_limit(
            STANDIN_VENDOR, STANDIN_VENDOR, explicit_lane=STANDIN_LANE)
    assert key == "lane:" + STANDIN_LANE and is_lane
    assert limit is None, "an unobserved plan must have no preset call count"


def test_direct_plan_calls_do_not_consume_program_memory_admission():
    admission = dispatch.Governor()._global_sem(is_lane=True)
    assert admission.acquire(timeout=0)
    assert admission.acquire(timeout=0)
    admission.release()
    admission.release()


def test_program_memory_reservation_lives_through_child_exit():
    events = []
    child = SimpleNamespace(poll=lambda: 0)
    reservation = object()
    guard = SimpleNamespace(
        reserve_machine_memory=lambda timeout, **kwargs: events.append("admitted") or True,
        take_machine_memory_reservation=lambda launched: reservation if launched is child else None,
        release_detached_machine_memory_reservation=lambda held: events.append(("released", held)),
        track_machine_memory_watcher=lambda watcher: None,
        _stop_watchers=threading.Event(),
        _watchers_lock=threading.Lock(),
        _watchers=set(),
    )

    def immediate_observer(*, target, args, daemon):
        return SimpleNamespace(start=lambda: target(*args))

    with patch.object(dispatch, "machine_guard_for_lane_program", return_value=guard), \
            patch.object(process_group_reaper.subprocess, "Popen", return_value=child), \
            patch.object(process_group_reaper, "record_owned_lane_group", return_value=None), \
            patch.object(process_group_reaper.threading, "Thread", side_effect=immediate_observer):
        returned = process_group_reaper.spawn_recorded_lane_process([STANDIN_LANE], lane=STANDIN_LANE)
    assert returned is child
    assert events == ["admitted", ("released", reservation)]


def test_unobserved_metered_vendor_has_no_concurrency_limit():
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("SPENDGUARD_DISPATCH_VENDOR_CONCURRENCY", None)
        os.environ.pop("SPENDGUARD_DISPATCH_VENDOR_CONCURRENCY_STANDIN_METERED", None)
        key, limit, _, is_lane = dispatch.Governor()._key_and_limit(
            STANDIN_VENDOR, STANDIN_VENDOR, skip_lane=True)
    assert key == "vendor:" + STANDIN_VENDOR and not is_lane
    assert limit is None, "metered calls follow the same evidence rule"


def test_persons_explicit_limit_remains_binding():
    with patch.dict(os.environ, {"SPENDGUARD_DISPATCH_LANE_CONCURRENCY_STANDIN_PLAN": str(USER_CAP)}):
        key, limit, _, _ = dispatch.Governor()._key_and_limit(
            STANDIN_VENDOR, STANDIN_VENDOR, explicit_lane=STANDIN_LANE)
        assert limit == USER_CAP
        dispatch.reset_connection_window(key)
        slots = []
        with patch.object(dispatch, "_xp_off", return_value=False):
            try:
                for _ in range(USER_CAP):
                    slots.append(dispatch._acquire_xp(key, limit, 0.0, adaptive=True))
                try:
                    dispatch._acquire_xp(key, limit, 0.0, adaptive=True)
                except dispatch.DispatchTimeout:
                    pass
                else:
                    raise AssertionError("a user-set cap must bind shared admission")
            finally:
                for slot in slots:
                    slot.release()
        assert dispatch.concurrency_evidence_for(key)["description"] == "set by you"


def test_two_refusals_then_acceptance_is_one_call_with_three_tries():
    responses = iter((
        {"status_code": lane_recovery.LANE_RATE_LIMIT_STATUS, "error_code": "rate_limited"},
        {"status_code": lane_recovery.LANE_RATE_LIMIT_STATUS, "error_code": "rate_limited"},
        {"text": "accepted"},
    ))
    proof = lane_recovery.LaneRecoveryProof(STANDIN_LANE)
    result = lane_recovery.retry_free_lane(lambda: next(responses), proof, wait_for_retry=lambda *_: None)
    assert result["text"] == "accepted"
    assert result["tries"] == proof.attempts == 3


def test_allowance_refusal_waits_for_declared_reset():
    clock = [STANDIN_CLOCK_START]
    sent_at = []

    def standin_call():
        sent_at.append(clock[0])
        if len(sent_at) == 1:
            return {"status_code": lane_recovery.LANE_RATE_LIMIT_STATUS,
                    "error_code": "quota_exhausted", "reset_at": STANDIN_ALLOWANCE_RESET}
        return {"text": "accepted"}

    def advance_clock(delay, deadline):
        clock[0] += delay

    proof = lane_recovery.LaneRecoveryProof(STANDIN_LANE)
    with patch.object(lane_recovery, "time", SimpleNamespace(time=lambda: clock[0],
                                                              monotonic=lambda: clock[0])):
        result = lane_recovery.retry_free_lane(standin_call, proof, deadline=STANDIN_DEADLINE,
                                               wait_for_retry=advance_clock)
    assert result["text"] == "accepted"
    assert sent_at == [STANDIN_CLOCK_START, STANDIN_ALLOWANCE_RESET]


def test_direct_provider_allowance_refusal_is_not_resent():
    sends = []
    refusal = {"error": {"code": "allowance_exhausted", "reset_at": STANDIN_ALLOWANCE_RESET}}

    def standin_http_send(*args, **kwargs):
        sends.append(True)
        raise urllib.error.HTTPError(zai_exec._base_url(), lane_recovery.LANE_RATE_LIMIT_STATUS,
                                     "refused", {}, io.BytesIO(json.dumps(refusal).encode()))

    with patch.object(zai_exec, "_key", return_value=os.urandom(16).hex()), \
            patch.object(zai_exec, "_open_zai_url", side_effect=standin_http_send), \
            patch.object(dispatch, "hold_plan_until_reset", return_value=True) as hold:
        result = zai_exec.run_prompt("standin", model="standin", max_tokens=1)
    assert result.get("error_code") == "allowance_exhausted", result
    assert result["reset_at"] == STANDIN_ALLOWANCE_RESET
    assert len(sends) == 1
    hold.assert_called_once()


def test_structured_acp_allowance_fields_survive_transport():
    envelope = {"code": -32000, "message": "refused",
                "data": {"code": "quota_exhausted", "reset_at": STANDIN_ALLOWANCE_RESET}}
    result = kimi_daemon._kimi_acp_provider_error(envelope)
    assert result["error_code"] == "quota_exhausted"
    assert result["reset_at"] == STANDIN_ALLOWANCE_RESET
    assert lane_recovery.provider_refusal_kind(result) == "allowance"


def test_vendor_business_codes_distinguish_allowance_and_overload():
    allowance = {"status_code": lane_recovery.LANE_RATE_LIMIT_STATUS,
                 "error_code": "1308", "next_flush_time": STANDIN_ALLOWANCE_RESET}
    overload = {"status_code": lane_recovery.LANE_RATE_LIMIT_STATUS, "error_code": "1305"}
    assert lane_recovery.provider_refusal_kind(allowance) == "allowance"
    assert dispatch.provider_allowance_reset_at(allowance) == STANDIN_ALLOWANCE_RESET
    assert lane_recovery.provider_refusal_kind(overload) == "overloaded"


def test_vendor_rate_code_needs_load_evidence_before_lowering():
    candidate = {"status_code": lane_recovery.LANE_RATE_LIMIT_STATUS, "error_code": "1302"}
    generic = {"status_code": lane_recovery.LANE_RATE_LIMIT_STATUS}
    assert lane_recovery.provider_refusal_kind(candidate) == "load_testable_rate_limit"
    assert lane_recovery.provider_refusal_kind(generic) == "too_fast"
    key = "lane:standin-rate-candidate"
    dispatch.reset_connection_window(key)
    _record_standin_result(key, STANDIN_TRUE_LIMIT + 1, refused=True)
    assert dispatch.concurrency_evidence_for(key)["limit"] is None
    _record_standin_result(key, STANDIN_TRUE_LIMIT)
    assert dispatch.concurrency_evidence_for(key)["limit"] == STANDIN_TRUE_LIMIT


if __name__ == "__main__":
    test_local_lane_gate_does_not_prevent_shared_upward_probe()
    test_shared_upward_probe_stays_below_persons_ceiling()
    test_unobserved_plan_has_no_concurrency_limit()
    test_direct_plan_calls_do_not_consume_program_memory_admission()
    test_program_memory_reservation_lives_through_child_exit()
    test_unobserved_metered_vendor_has_no_concurrency_limit()
    test_persons_explicit_limit_remains_binding()
    test_standin_vendor_limits_are_learned_from_load()
    test_standin_vendor_sustains_real_admission_at_true_limits()
    test_standin_window_changes_and_ignores_old_burst()
    test_unrelated_refusals_do_not_lower_window()
    test_fast_refusal_is_learned_when_slower_acceptance_arrives()
    test_shared_slots_admit_the_observed_capacity()
    test_waiting_call_probes_above_a_learned_limit_before_deadline()
    test_separate_programs_share_the_same_observed_admission()
    test_measured_memory_admission_uses_footprint()
    test_memory_guard_starts_program_after_bounded_memory_wait()
    test_two_refusals_then_acceptance_is_one_call_with_three_tries()
    test_allowance_refusal_waits_for_declared_reset()
    test_direct_provider_allowance_refusal_is_not_resent()
    test_structured_acp_allowance_fields_survive_transport()
    test_vendor_business_codes_distinguish_allowance_and_overload()
    test_vendor_rate_code_needs_load_evidence_before_lowering()
