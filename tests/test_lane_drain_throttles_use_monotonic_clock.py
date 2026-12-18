"""Drain polling and dedup throttles use the process elapsed clock."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-drain-throttles-uses-monotonic-clock-")

import time
from spendguard.manage.token_operations import lane_queue

_DRAIN_WALL_START = 1000.0
_DRAIN_ELAPSED_START = 1.0
_DRAIN_INTERVAL = 10.0
_DRAIN_STEP = 100.0
_DRAIN_ITERATIONS = 2
_DRAIN_ROW = {"intent": "clock-test", "task": "clock test", "id": "clock-row"}


class _DrainClockProxy:
    def __init__(self, wall_step, elapsed_step):
        self.wall_step = wall_step
        self.elapsed_step = elapsed_step
        self.stepped = False

    def time(self):
        return _DRAIN_WALL_START + (self.wall_step if self.stepped else 0.0)

    def monotonic(self):
        return _DRAIN_ELAPSED_START + (self.elapsed_step if self.stepped else 0.0)

    def __getattr__(self, name):
        return getattr(time, name)


def _exercise_drain_throttle_clock(monkeypatch, wall_step, elapsed_step, iterations):
    clock = _DrainClockProxy(wall_step, elapsed_step)
    counts = {"dedup": 0, "poll": 0}
    monkeypatch.setattr(lane_queue, "time", clock)
    monkeypatch.setattr(lane_queue, "_qcfg", lambda name, default: {
        "queue_dedup_interval_s": _DRAIN_INTERVAL,
        "queue_planner_poll_s": _DRAIN_INTERVAL,
        "queue_planner_tick": False,
        "queue_planner_poll": True,
    }.get(name, default))
    monkeypatch.setattr(lane_queue, "_overloaded", lambda ceiling: False)
    monkeypatch.setattr(lane_queue, "dedup_pending_against_done", lambda: counts.__setitem__("dedup", counts["dedup"] + 1) or {})
    monkeypatch.setattr(lane_queue, "lease", lambda *args, **kwargs: [
        dict(_DRAIN_ROW, worker=kwargs["worker"], lease_until=lane_queue._iso(lane_queue._utcnow()))])
    monkeypatch.setattr(lane_queue, "_require_queue_gate", lambda *args: None)
    monkeypatch.setattr(lane_queue, "settle", lambda *args, **kwargs: True)
    monkeypatch.setattr(lane_queue, "optimize_queue_db", lambda: None)
    monkeypatch.setattr(lane_queue, "queue_depth", lambda: {"pending": 0, "leased": 0, "queued_batch": 0})
    monkeypatch.setattr(lane_queue._execution_accessors, "resolve_poll", lambda: counts.__setitem__("poll", counts["poll"] + 1))
    def delegate_boundary(*args, **kwargs):
        clock.stepped = True
        return [{"text": "ok"}]
    monkeypatch.setattr(lane_queue.routing_accessors, "resolve_bulk_delegate", delegate_boundary)
    lane_queue._drain_locked("worker", 1, 1, 1, 0, 1, False, iterations)
    return counts


def test_lane_drain_wall_step_does_not_advance_throttles(monkeypatch):
    assert _exercise_drain_throttle_clock(monkeypatch, _DRAIN_STEP, 0.0, _DRAIN_ITERATIONS) == {"dedup": 1, "poll": 1}, "wall step advanced drain throttles"


def test_lane_drain_monotonic_step_advances_throttles(monkeypatch):
    assert _exercise_drain_throttle_clock(monkeypatch, 0.0, _DRAIN_STEP, _DRAIN_ITERATIONS) == {"dedup": 2, "poll": 2}, "monotonic step did not advance drain throttles"


def test_lane_drain_near_zero_runs_first_throttles(monkeypatch):
    assert _exercise_drain_throttle_clock(monkeypatch, 0.0, 0.0, 1) == {"dedup": 1, "poll": 1}, "first drain throttles did not run"


if __name__ == "__main__":
    import sys
    from pytest import MonkeyPatch

    drain_clock_cases = (test_lane_drain_wall_step_does_not_advance_throttles,
                         test_lane_drain_monotonic_step_advances_throttles,
                         test_lane_drain_near_zero_runs_first_throttles)
    for drain_clock_case in drain_clock_cases:
        if len(sys.argv) > 1 and drain_clock_case.__name__ not in sys.argv[1:]:
            continue
        with MonkeyPatch.context() as drain_clock_patch:
            drain_clock_case(drain_clock_patch)
        print(f"PASS {drain_clock_case.__name__}")
