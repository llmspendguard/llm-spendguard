"""Gated call and stream latencies follow the elapsed clock."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gated-call-latency-uses-monotonic-clock-")

import asyncio
import time
from types import SimpleNamespace

from spendguard.generate.spend_capture import realtime_spend_recorder
from spendguard.manage.admission import billed_ceiling_door, gate

_GATE_WALL_ORIGIN = 10000.0
_GATE_MONOTONIC_ORIGIN = 100.0
_GATE_CLOCK_STEP = 40.0
_GATE_ZERO_ELAPSED = 0.0
_GATE_TOKEN_COUNT = 0
_GATE_MODEL = "clock-test"


class _GateClockProxy:
    def __init__(self, wall_step, elapsed_step):
        self.wall_step = wall_step
        self.elapsed_step = elapsed_step
        self.stepped = False

    def time(self):
        return _GATE_WALL_ORIGIN + (self.wall_step if self.stepped else _GATE_ZERO_ELAPSED)

    def monotonic(self):
        return _GATE_MONOTONIC_ORIGIN + (self.elapsed_step if self.stepped else _GATE_ZERO_ELAPSED)

    def __getattr__(self, name):
        return getattr(time, name)


def _exercise_gated_latency_clock(monkeypatch, wall_step, elapsed_step):
    clock = _GateClockProxy(wall_step, elapsed_step)
    monkeypatch.setattr(gate, "time", clock)
    monkeypatch.setattr(realtime_spend_recorder, "time", clock)
    monkeypatch.setattr(gate, "_disabled", lambda: False)
    recorded = []
    monkeypatch.setattr(gate, "_rt_account", lambda *args, **kw: recorded.append(kw.get("latency", args[-1])))

    def call_boundary(*args, **kwargs):
        clock.stepped = True
        return object()

    async def async_call_boundary(*args, **kwargs):
        return call_boundary(*args, **kwargs)

    for original, is_async in ((call_boundary, False), (async_call_boundary, True)):
        clock.stepped = False
        wrapped = gate._wrap_gated(original, is_async, post=lambda kw, result, start:
                                   gate._account_failopen(result, _GATE_MODEL, kw, None, None, start, False))
        result = wrapped(object())
        if is_async:
            asyncio.run(result)
        assert recorded.pop() == elapsed_step, "gated call latency followed wall clock"

    monkeypatch.setattr(billed_ceiling_door, "scoped_sdk_stream_reservation", lambda *a, **kw: None)
    monkeypatch.setattr(billed_ceiling_door, "wrap_billed_stream_manager", lambda manager, *a: manager)
    for wrapper in (gate._wrap_stream, gate._wrap_async_stream):
        clock.stepped = False
        manager = wrapper(lambda *a, **kw: object(), "final",
                          lambda kw: (None, _GATE_TOKEN_COUNT, _GATE_TOKEN_COUNT), None)(object())
        clock.stepped = True
        manager.record(object())
        assert recorded.pop() == elapsed_step, "stream manager latency followed wall clock"

    for streamed in (False, True):
        clock.stepped = False
        start = clock.monotonic()
        clock.stepped = True
        if streamed:
            monkeypatch.setattr(gate, "_observe_stream", lambda *a: (_ for _ in ()).throw(RuntimeError()))
        gate._account_failopen(object(), _GATE_MODEL, {"stream": streamed}, None, None, start, False)
        assert recorded.pop() == elapsed_step, "fail-open latency followed wall clock"

    clock.stepped = False
    start = clock.monotonic()
    def stream_boundary():
        clock.stepped = True
        yield object()
    observed = []
    list(realtime_spend_recorder._observe_stream(stream_boundary(), _GATE_MODEL, {},
         lambda kw: (_GATE_MODEL, 0, 0), start, False,
         record_rt=lambda *args, **kw: observed.append(args[5])))
    assert observed == [elapsed_step], "observed stream latency followed wall clock"

    clock.stepped = False
    start = clock.monotonic()
    def billed_stream_boundary():
        clock.stepped = True
        yield SimpleNamespace(usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1))
    billed = []
    list(realtime_spend_recorder._observe_stream(billed_stream_boundary(), _GATE_MODEL, {},
         lambda kw: (_GATE_MODEL, 0, 0), start, False,
         record_rt=lambda *args, **kw: billed.append(args[5])))
    assert billed == [elapsed_step], "billed stream latency followed wall clock"


def test_gated_wall_step_does_not_inflate_latency(monkeypatch):
    _exercise_gated_latency_clock(monkeypatch, _GATE_CLOCK_STEP, _GATE_ZERO_ELAPSED)


def test_gated_monotonic_step_appears_in_latency(monkeypatch):
    _exercise_gated_latency_clock(monkeypatch, _GATE_ZERO_ELAPSED, _GATE_CLOCK_STEP)


if __name__ == "__main__":
    import sys
    from pytest import MonkeyPatch

    gate_clock_cases = (test_gated_wall_step_does_not_inflate_latency,
                        test_gated_monotonic_step_appears_in_latency)
    for gate_clock_case in gate_clock_cases:
        if len(sys.argv) > 1 and gate_clock_case.__name__ not in sys.argv[1:]:
            continue
        with MonkeyPatch.context() as gate_clock_patch:
            gate_clock_case(gate_clock_patch)
        print(f"PASS {gate_clock_case.__name__}")
