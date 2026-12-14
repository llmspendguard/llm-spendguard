"""Device linking uses elapsed time for its approval deadline."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-saas-link-monotonic-")

import sys
import time
from types import SimpleNamespace

from spendguard.egress import saas

_LINK_TIMEOUT = 4
_LINK_WALL_ORIGIN = 10000
_LINK_MONOTONIC_ORIGIN = 100
_CLOCK_STEP = _LINK_TIMEOUT * 10
_FIRST_POLL = 1
_EMAIL = "clock@example.invalid"


def _saas_link_clock_scenario(monkeypatch, *, wall_step, monotonic_step):
    polls = []
    def fake_request(method, path, payload):
        if not polls:
            polls.append("start")
            return {"code": "code", "link_url": "url", "device_token": "token"}
        polls.append("poll")
        return {"status": "approved", "email": _EMAIL} if len(polls) > 2 else {"status": "pending"}
    proxy = SimpleNamespace(time=lambda: _LINK_WALL_ORIGIN + (wall_step if len(polls) > 1 else 0),
                            monotonic=lambda: _LINK_MONOTONIC_ORIGIN + (monotonic_step if len(polls) > 1 else 0),
                            sleep=lambda _: None)
    monkeypatch.setattr(saas, "time", proxy)
    # Older source imports time locally; supply the same proxy to that import.
    monkeypatch.setitem(sys.modules, "time", proxy)
    monkeypatch.setattr(saas, "ready", lambda: (True, "ready"))
    monkeypatch.setattr(saas, "_request", fake_request)
    monkeypatch.setattr(saas, "_persist_contributor", lambda _: True)
    return saas.link(open_browser=False, timeout=_LINK_TIMEOUT), len(polls) - _FIRST_POLL


def test_saas_link_wall_step_preserves_deadline(monkeypatch):
    result, polls = _saas_link_clock_scenario(monkeypatch, wall_step=_CLOCK_STEP, monotonic_step=0)
    assert result.get("linked") == _EMAIL, "wall clock step ended approval deadline early"


def test_saas_link_monotonic_step_ends_deadline(monkeypatch):
    result, polls = _saas_link_clock_scenario(monkeypatch, wall_step=0, monotonic_step=_CLOCK_STEP)
    assert result.get("error") == "timed out waiting for approval", "monotonic step did not end approval deadline"
    assert polls == _FIRST_POLL


if __name__ == "__main__":
    import sys
    from pytest import MonkeyPatch
    for case in (test_saas_link_wall_step_preserves_deadline, test_saas_link_monotonic_step_ends_deadline):
        if len(sys.argv) > 1 and case.__name__ not in sys.argv[1:]:
            continue
        with MonkeyPatch.context() as patch:
            case(patch)
        print(f"PASS {case.__name__}")
