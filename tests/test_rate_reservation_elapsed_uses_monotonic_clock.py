"""Shared rate rows use wall time while reservation waits use elapsed time."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-rate-reservation-monotonic-")

import contextlib
import inspect
import time
from types import SimpleNamespace

from spendguard.manage.token_operations import xp_rate_window
from spendguard import ledger_writer
from spendguard.store.spend_search import ledger_read_accessors

_RATE_WALL_ORIGIN = 10000.0
_RATE_MONOTONIC_ORIGIN = 1000.0
_DEADLINE = 10.0
_STEP = _DEADLINE * 2
_WAIT = 1.0
_REAL_ELAPSED = 0.01
_KEY = "clock-reservation"
_LIMITS = [(_DEADLINE, 1, None)]


def _rate_elapsed_clock_setup(monkeypatch, clocks, commit):
    monkeypatch.setattr(xp_rate_window, "time", SimpleNamespace(time=lambda: clocks["wall"], monotonic=lambda: clocks["mono"], sleep=time.sleep))
    monkeypatch.setattr(xp_rate_window, "_xp_rate_off", lambda: False)
    monkeypatch.setattr(ledger_read_accessors, "resolve_effective_ledger_admission_deadline", lambda deadline: deadline)
    monkeypatch.setattr(ledger_read_accessors, "resolve_ledger_request_scope", lambda **kwargs: contextlib.nullcontext())
    monkeypatch.setattr(ledger_writer, "run_ledger_write", lambda fn, **kwargs: commit())


def test_rate_reservation_wall_step_preserves_budget(monkeypatch):
    clocks = {"wall": _RATE_WALL_ORIGIN, "mono": _RATE_MONOTONIC_ORIGIN}
    calls = []
    def commit():
        calls.append(True)
        if len(calls) == 1:
            clocks["wall"] += _STEP
            return False, _WAIT
        return True, 0.0
    _rate_elapsed_clock_setup(monkeypatch, clocks, commit)
    waited = xp_rate_window.reserve(_KEY, _LIMITS, deadline_s=_DEADLINE, clock=lambda: clocks["wall"], sleep=lambda _: None)
    assert 0.0 <= waited < _DEADLINE
    assert len(calls) == 2


def test_rate_reservation_monotonic_step_records_wait(monkeypatch):
    clocks = {"wall": _RATE_WALL_ORIGIN, "mono": _RATE_MONOTONIC_ORIGIN}
    def commit():
        started = time.monotonic()
        while time.monotonic() - started < _REAL_ELAPSED:
            pass
        return True, 0.0
    _rate_elapsed_clock_setup(monkeypatch, clocks, commit)
    waited = xp_rate_window.reserve(_KEY, _LIMITS, deadline_s=_DEADLINE, clock=lambda: clocks["wall"], sleep=lambda _: None)
    assert waited >= _REAL_ELAPSED, f"expected at least {_REAL_ELAPSED}s, got {waited}s"
    parameters = inspect.signature(xp_rate_window.reserve).parameters
    assert parameters["elapsed_clock"].default is time.monotonic
    assert parameters["clock"].default is time.time
    clocks["mono"] = _RATE_MONOTONIC_ORIGIN
    attempts = []
    def saturated_commit():
        attempts.append(True)
        clocks["mono"] += _STEP
        return False, _WAIT
    _rate_elapsed_clock_setup(monkeypatch, clocks, saturated_commit)
    try:
        xp_rate_window.reserve(_KEY, _LIMITS, deadline_s=_DEADLINE, clock=lambda: clocks["wall"],
                               sleep=lambda _: None, elapsed_clock=lambda: clocks["mono"])
    except xp_rate_window.RateDeadline:
        pass
    else:
        raise AssertionError("monotonic deadline did not expire")
    assert len(attempts) == 1


if __name__ == "__main__":
    from pytest import MonkeyPatch
    for case in (test_rate_reservation_wall_step_preserves_budget, test_rate_reservation_monotonic_step_records_wait):
        patch = MonkeyPatch()
        try:
            case(patch)
            print(f"PASS {case.__name__}")
        finally:
            patch.undo()
