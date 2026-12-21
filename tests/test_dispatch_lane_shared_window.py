"""Lane congestion updates a shared window and limits subsequent cross-process slots."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-lane-window-")

import os
from unittest.mock import patch

from spendguard import dispatch

LANE = "zai-coding"
KEY = "lane:" + LANE
CEILING = 4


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


if __name__ == "__main__":
    test_lane_shared_window_shrink_grow_and_admission()
    test_reduced_ceiling_counts_previously_allocated_slots()
    test_lane_growth_coordination_failure_preserves_success()
    print("PASS")
