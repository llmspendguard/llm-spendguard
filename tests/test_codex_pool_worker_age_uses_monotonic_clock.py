"""Codex worker age follows elapsed time while events retain wall time."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-pool-age-monotonic-")

import threading
import time
from collections import Counter, deque
from types import SimpleNamespace

from spendguard.manage.token_operations import codex_daemon, dispatch

_CLOCK_WALL_ORIGIN = 10000
_CLOCK_MONOTONIC_ORIGIN = 100
_CLOCK_STEP = 20
_ZERO_AGE = 0


def _codex_pool_age_scenario(monkeypatch, *, wall_step, monotonic_step):
    worker = object()
    pool = codex_daemon._CodexDaemonPool.__new__(codex_daemon._CodexDaemonPool)
    pool._pool_lock = threading.Condition()
    pool._pool_lifecycle_events = deque()
    pool._pool_lifecycle_counts = Counter()
    pool._pool_retirement_reasons = Counter()
    pool._pool_worker_started = {}
    pool._workers = [worker]
    pool._idle_workers = [worker]
    pool._pool_leases = {}
    pool._pool_last_errors = {}
    pool._pool_degraded = {}
    pool._started_sizing = {}
    pool._configured_size = pool._size = 1
    pool._binding_setting = pool._binding_value = None
    elapsed = [False]
    proxy = SimpleNamespace(time=lambda: _CLOCK_WALL_ORIGIN + (wall_step if elapsed[0] else 0),
                            monotonic=lambda: _CLOCK_MONOTONIC_ORIGIN + (monotonic_step if elapsed[0] else 0))
    monkeypatch.setattr(codex_daemon, "time", proxy)
    monkeypatch.setattr(dispatch, "codex_pool_sizing_snapshot", lambda *args: {})
    pool._pool_record_lifecycle("spawn", "clock test", worker)
    elapsed[0] = True
    status = pool.pool_lifecycle_status()
    assert status["events"][0]["timestamp"] == _CLOCK_WALL_ORIGIN
    return status["workers"][0]["age_s"]


def test_codex_pool_age_ignores_wall_step(monkeypatch):
    assert _codex_pool_age_scenario(monkeypatch, wall_step=_CLOCK_STEP, monotonic_step=0) == _ZERO_AGE, "wall clock inflated worker age"


def test_codex_pool_age_tracks_monotonic_step(monkeypatch):
    assert _codex_pool_age_scenario(monkeypatch, wall_step=0, monotonic_step=_CLOCK_STEP) == _CLOCK_STEP, "worker age ignored monotonic elapsed time"


if __name__ == "__main__":
    import sys
    from pytest import MonkeyPatch
    for case in (test_codex_pool_age_ignores_wall_step, test_codex_pool_age_tracks_monotonic_step):
        if len(sys.argv) > 1 and case.__name__ not in sys.argv[1:]:
            continue
        with MonkeyPatch.context() as patch:
            case(patch)
        print(f"PASS {case.__name__}")
