"""Lane congestion updates a shared window and limits subsequent cross-process slots."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-lane-window-")

import os
import threading
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard import dispatch

LANE = "zai-coding"
KEY = "lane:" + LANE
CEILING = 4
RESET_VENDOR = "reset-test-vendor"
POLL_TEST_MS = 437
POLL_TEST_DEADLINE_S = 5


def test_lane_admission_uses_configured_poll_interval():
    class PollObserved(Exception):
        pass

    def observe_poll(seconds):
        assert seconds == POLL_TEST_MS / dispatch.LANE_AIMD_MILLISECONDS_PER_SECOND
        raise PollObserved

    with patch.dict(os.environ, {"SPENDGUARD_DISPATCH_LANE_ADMISSION_POLL_MS": str(POLL_TEST_MS)}):
        held = dispatch._acquire_xp(KEY, 1, POLL_TEST_DEADLINE_S)
        try:
            for adaptive in (False, True):
                try:
                    with patch.object(dispatch, "time", private_module_time(
                            dispatch, sleep=Mock(side_effect=observe_poll))):
                        dispatch._acquire_xp(KEY, 1, POLL_TEST_DEADLINE_S, adaptive=adaptive)
                except PollObserved:
                    pass
                else:
                    raise AssertionError("cross-process admission did not poll")
        finally:
            held.release()
        governor = dispatch.Governor()
        condition = threading.Condition()
        governor._lane_admissions[KEY] = [condition, 1, 0]
        try:
            with patch.object(dispatch, "_lane_window_current", return_value=1), \
                    patch.object(condition, "wait", side_effect=observe_poll):
                governor._lane_transition_admit(KEY, "interactive", POLL_TEST_DEADLINE_S)
        except PollObserved:
            pass
        else:
            raise AssertionError("in-process admission did not poll")


def test_lane_shared_window_shrink_grow_and_admission():
    os.environ["SPENDGUARD_DISPATCH_LANE_CONCURRENCY"] = str(CEILING)
    os.environ["SPENDGUARD_DISPATCH_LANE_AIMD_GROW_DEBOUNCE_MS"] = "0"
    dispatch.reset_connection_window(KEY)
    dispatch.shrink_connection_window(KEY)
    reader = dispatch._LearnedLimits()
    assert reader.for_vendor(KEY)["conn"] < CEILING
    cap = reader.for_vendor(KEY)["conn"]
    held = [dispatch._acquire_xp(KEY, CEILING, 1) for _ in range(cap)]
    try:
        try:
            dispatch._acquire_xp(KEY, CEILING, 0.05, adaptive=True)
        except dispatch.DispatchTimeout:
            pass
        else:
            raise AssertionError("lane admitted beyond the learned window")
    finally:
        for slot in held:
            slot.release()
    for _ in range(CEILING):
        dispatch._GROW_AT.clear()
        dispatch.grow_connection_window(KEY)
    assert dispatch._LearnedLimits().for_vendor(KEY)["conn"] == CEILING


def test_reduced_ceiling_counts_previously_allocated_slots():
    dispatch.reset_connection_window(KEY)
    held = [dispatch._acquire_xp(KEY, CEILING, 1, adaptive=True) for _ in range(CEILING)]
    try:
        held[0].release()
        held.pop(0)
        try:
            dispatch._acquire_xp(KEY, 2, 0.05, adaptive=True)
        except dispatch.DispatchTimeout:
            pass
        else:
            raise AssertionError("held slots above the reduced ceiling were ignored")
    finally:
        for slot in held:
            slot.release()


def test_lane_growth_coordination_failure_preserves_success():
    with patch.object(dispatch, "_acquire_xp", side_effect=dispatch.DispatchTimeout("busy")) as acquire:
        dispatch.grow_connection_window(KEY)
    acquire.assert_called_once()


def test_lane_reset_retains_held_slot_scan_extent():
    for reset_key in (KEY, None):
        dispatch.reset_connection_window(KEY)
        held = [dispatch._acquire_xp(KEY, CEILING, 1, adaptive=True) for _ in range(CEILING)]
        try:
            held.pop(0).release()
            dispatch.reset_connection_window(reset_key)
            try:
                dispatch._acquire_xp(KEY, 2, 0.05, adaptive=True)
            except dispatch.DispatchTimeout:
                pass
            else:
                raise AssertionError("reset forgot active slots above the reduced ceiling")
        finally:
            for slot in held:
                slot.release()


def test_reset_preserves_live_metered_connection():
    governor = dispatch.Governor()
    vendor = RESET_VENDOR
    key = "vendor:" + vendor
    with patch.object(dispatch, "_GOV", governor), patch.object(dispatch, "_learned_conn", return_value=1):
        governor._conn_admit(key, vendor, 1)
        try:
            dispatch.reset_connection_window(vendor)
            try:
                governor._conn_admit(key, vendor, 0.05)
            except dispatch.DispatchTimeout:
                pass
            else:
                governor._conn_release(key)
                raise AssertionError("reset erased a live connection")
        finally:
            governor._conn_release(key)


def test_explicit_lane_admission_shares_window_without_routing():
    dispatch.reset_connection_window(KEY)
    with patch.object(dispatch._execution_accessors, "resolve__lane_for", return_value=None):
        dispatch.acquire_explicit_lane(LANE, 1)
        try:
            assert dispatch.holding()
            with patch.object(dispatch, "_lane_window_current", return_value=1):
                try:
                    dispatch._acquire_xp(KEY, CEILING, 0.05, adaptive=True)
                except dispatch.DispatchTimeout:
                    pass
                else:
                    raise AssertionError("explicit admission did not hold the lane window")
        finally:
            dispatch.release_explicit_lane(LANE)


def test_lane_release_survives_ceiling_change():
    os.environ["SPENDGUARD_DISPATCH_LANE_CONCURRENCY"] = str(CEILING)
    with patch.object(dispatch._execution_accessors, "resolve__lane_for", return_value=(LANE, None)):
        dispatch.acquire(LANE, LANE, 1)
        acquired_bucket = dispatch._GOV._buckets[KEY]
        os.environ["SPENDGUARD_DISPATCH_LANE_CONCURRENCY"] = str(CEILING - 1)
        try:
            dispatch.release(LANE, LANE)
            assert acquired_bucket.in_flight == 0, "release left the original bucket occupied"
        finally:
            os.environ["SPENDGUARD_DISPATCH_LANE_CONCURRENCY"] = str(CEILING)


def test_lane_reconfiguration_counts_holders_across_bucket_generations():
    governor = dispatch.Governor()
    settings = {"SPENDGUARD_DISPATCH_XP_OFF": "1",
                "SPENDGUARD_DISPATCH_LANE_CONCURRENCY": "2",
                "SPENDGUARD_DISPATCH_REALTIME_RESERVE": "1"}
    with patch.dict(os.environ, settings):
        governor.acquire(LANE, LANE, 1, sla_class="batch", explicit_lane=LANE)
        try:
            # Changing the reserve reconstructs the underlying bucket while a batch still owns a slot.
            os.environ["SPENDGUARD_DISPATCH_LANE_CONCURRENCY"] = "3"
            os.environ["SPENDGUARD_DISPATCH_REALTIME_RESERVE"] = "2"
            try:
                governor.acquire(LANE, LANE, 0.05, sla_class="batch", explicit_lane=LANE)
            except dispatch.DispatchTimeout:
                pass
            else:
                governor.release(LANE, LANE)
                raise AssertionError("reconfiguration forgot the existing batch holder")
        finally:
            governor.release(LANE, LANE)


def test_local_lane_admission_honors_learned_window():
    for cross_process_disabled, fcntl in ((True, dispatch._fcntl), (False, None)):
        governor = dispatch.Governor()
        with patch.dict(os.environ, {"SPENDGUARD_DISPATCH_XP_OFF": str(int(cross_process_disabled))}), \
                patch.object(dispatch, "_fcntl", fcntl), \
                patch.object(dispatch, "_configured_lane_capacity", return_value=CEILING), \
                patch.object(dispatch, "_lane_window_current", return_value=1):
            governor.acquire(LANE, LANE, 1, explicit_lane=LANE)
            try:
                try:
                    governor.acquire(LANE, LANE, 0.05, explicit_lane=LANE)
                except dispatch.DispatchTimeout:
                    pass
                else:
                    governor.release(LANE, LANE)
                    raise AssertionError("local admission exceeded the learned lane window")
            finally:
                governor.release(LANE, LANE)


def test_lane_reconfiguration_preserves_rate_debt():
    governor = dispatch.Governor()
    limits = [KEY, 2, 1, True]
    with patch.object(governor, "_key_and_limit", side_effect=lambda *args, **kwargs: tuple(limits)):
        bucket = governor._bucket(LANE, LANE)
        assert bucket._rpm_wait_s() == 0
        limits[1] = 3
        rebuilt = governor._bucket(LANE, LANE)
        assert rebuilt._rpm_wait_s() > 0, "reconfiguration reset the rate allowance"


def test_waiting_lane_uses_current_rate_configuration():
    governor = dispatch.Governor()
    stale = (KEY, 2, 1, True)
    current = (KEY, 2, 2, True)
    with patch.object(governor, "_key_and_limit", return_value=current):
        bucket = governor._bucket(LANE, LANE, resolved=stale)
    assert bucket.rpm == current[2], "stale waiter restored an old rate"


def test_cross_process_claim_refreshes_changed_ceiling():
    with patch.object(dispatch, "_lane_window_ceiling", return_value=1), \
            patch.object(dispatch, "_lane_window_current", side_effect=lambda key, ceiling: ceiling):
        first = dispatch._acquire_xp(KEY, CEILING, 1, adaptive=True)
        try:
            try:
                second = dispatch._acquire_xp(KEY, CEILING, 0.05, adaptive=True)
            except dispatch.DispatchTimeout:
                pass
            else:
                second.release()
                raise AssertionError("cross-process claim used the old ceiling")
        finally:
            first.release()


def test_rate_waiter_observes_disabled_pacing():
    governor = dispatch.Governor()
    limits = [KEY, 2, 1, True]
    entered, completed = threading.Event(), threading.Event()
    with patch.object(governor, "_key_and_limit", side_effect=lambda *args, **kwargs: tuple(limits)):
        bucket = governor._bucket(LANE, LANE)
        assert bucket._rpm_wait_s() == 0

        original_wait = dispatch._Bucket._rpm_wait_s

        def observe_wait(current):
            delay = original_wait(current)
            if delay > 0:
                entered.set()
            return delay

        def wait_for_rate():
            try:
                governor.acquire(LANE, LANE, 1, explicit_lane=LANE)
                governor.release(LANE, LANE)
            finally:
                completed.set()

        with patch.object(dispatch._Bucket, "_rpm_wait_s", observe_wait):
            worker = threading.Thread(target=wait_for_rate)
            worker.start()
            assert entered.wait(1)
            limits[2] = 0
            prompt = completed.wait(0.5)
            worker.join(2)
        assert prompt, "rate waiter did not observe disabled pacing promptly"


def test_suspended_lane_releases_slot_and_failed_reacquire_pairs_release():
    dispatch.acquire_explicit_lane(LANE, 1)
    token = dispatch.suspend_current_admission()
    assert dispatch.holding()
    with patch.object(dispatch, "_lane_window_current", return_value=1):
        other = dispatch._acquire_xp(KEY, CEILING, 1, adaptive=True)
        try:
            assert not dispatch.reacquire_suspended_admission(token, 0.05)
            assert dispatch.holding()
        finally:
            other.release()
    dispatch.release_explicit_lane(LANE)
    assert not dispatch.holding()


def test_suspended_lane_reacquires_original_admission():
    dispatch.acquire_explicit_lane(LANE, 1)
    assert dispatch.holding_explicit_lane(LANE)
    assert not dispatch.holding_explicit_lane(LANE + "-other")
    token = dispatch.suspend_current_admission()
    assert not dispatch.holding_explicit_lane(LANE)
    assert dispatch.reacquire_suspended_admission(token, 1)
    try:
        assert dispatch.holding_explicit_lane(LANE)
        assert dispatch._GOV._buckets[KEY].in_flight == 1
    finally:
        dispatch.release_explicit_lane(LANE)


if __name__ == "__main__":
    test_lane_admission_uses_configured_poll_interval()
    test_local_lane_admission_honors_learned_window()
    test_cross_process_claim_refreshes_changed_ceiling()
    test_rate_waiter_observes_disabled_pacing()
    test_waiting_lane_uses_current_rate_configuration()
    test_lane_reconfiguration_preserves_rate_debt()
    test_lane_reconfiguration_counts_holders_across_bucket_generations()
    test_lane_release_survives_ceiling_change()
    test_suspended_lane_releases_slot_and_failed_reacquire_pairs_release()
    test_suspended_lane_reacquires_original_admission()
    test_lane_shared_window_shrink_grow_and_admission()
    test_reduced_ceiling_counts_previously_allocated_slots()
    test_lane_growth_coordination_failure_preserves_success()
    test_lane_reset_retains_held_slot_scan_extent()
    test_reset_preserves_live_metered_connection()
    test_explicit_lane_admission_shares_window_without_routing()
    print("PASS")
