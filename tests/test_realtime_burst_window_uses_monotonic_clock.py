"""Realtime burst windows and warning throttles use elapsed time."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-realtime-burst-monotonic-")

import time
from types import SimpleNamespace

from spendguard.manage.admission import bulkgate

_WINDOW = 10.0
_STEP = _WINDOW * 2
_PREVIEW = 1
_BURST_WALL_ORIGIN = 10000.0
_BURST_MONOTONIC_ORIGIN = 1000.0
_ZERO = 0.0
_SIGNATURE = "clock-window"
_MODEL = "offline"


def _realtime_burst_clock_setup(monkeypatch, wall, monotonic):
    monkeypatch.setattr(bulkgate, "time", SimpleNamespace(time=wall, monotonic=monotonic, sleep=time.sleep))
    monkeypatch.setattr(bulkgate, "_rt_window", {})
    monkeypatch.setattr(bulkgate, "_rt_warned", {})
    monkeypatch.setattr(bulkgate, "rt_window_sec", lambda: _WINDOW)
    monkeypatch.setattr(bulkgate, "preview_max", lambda: _PREVIEW)


def test_realtime_burst_wall_step_preserves_window(monkeypatch):
    clocks = {"wall": _BURST_WALL_ORIGIN, "mono": _BURST_MONOTONIC_ORIGIN}
    _realtime_burst_clock_setup(monkeypatch, lambda: clocks["wall"], lambda: clocks["mono"])
    assert bulkgate.check_realtime(_SIGNATURE, _MODEL, never_block=True) == "preview"
    clocks["wall"] += _STEP
    assert bulkgate.check_realtime(_SIGNATURE, _MODEL, never_block=True) == "allow:lane-warn"


def test_realtime_burst_monotonic_step_expires_window(monkeypatch):
    clocks = {"wall": _BURST_WALL_ORIGIN, "mono": _BURST_MONOTONIC_ORIGIN}
    _realtime_burst_clock_setup(monkeypatch, lambda: clocks["wall"], lambda: clocks["mono"])
    assert bulkgate.check_realtime(_SIGNATURE, _MODEL, never_block=True) == "preview"
    clocks["mono"] += _STEP
    assert bulkgate.check_realtime(_SIGNATURE, _MODEL, never_block=True) == "preview"


def test_realtime_burst_first_warning_near_boot(monkeypatch, capsys):
    _realtime_burst_clock_setup(monkeypatch, lambda: _BURST_WALL_ORIGIN, lambda: _ZERO)
    bulkgate.check_realtime(_SIGNATURE, _MODEL, never_block=True)
    bulkgate.check_realtime(_SIGNATURE, _MODEL, never_block=True)
    assert "REALTIME BURST" in capsys.readouterr().err, "first warning missing near boot"
    monkeypatch.setattr(bulkgate, "mode", lambda: "warn")
    monkeypatch.setattr(bulkgate, "check_bulk", lambda *args, **kwargs: "checked")
    bulkgate._rt_window.clear()
    bulkgate._rt_warned.clear()
    bulkgate.check_realtime(_SIGNATURE, _MODEL)
    assert bulkgate.check_realtime(_SIGNATURE, _MODEL) == "checked", "first bulk check missing near boot"


if __name__ == "__main__":
    from pytest import MonkeyPatch
    from contextlib import redirect_stderr
    from io import StringIO

    class _RealtimeCapture:
        def __init__(self, stream):
            self.stream = stream

        def readouterr(self):
            return SimpleNamespace(err=self.stream.getvalue())

    for case in (test_realtime_burst_wall_step_preserves_window,
                 test_realtime_burst_monotonic_step_expires_window,
                 test_realtime_burst_first_warning_near_boot):
        patch = MonkeyPatch()
        try:
            if case is test_realtime_burst_first_warning_near_boot:
                stream = StringIO()
                with redirect_stderr(stream):
                    case(patch, _RealtimeCapture(stream))
            else:
                case(patch)
            print(f"PASS {case.__name__}")
        finally:
            patch.undo()
