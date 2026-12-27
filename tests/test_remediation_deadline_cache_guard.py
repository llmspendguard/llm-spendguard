"""Regression guards for remediation cache identity, expiry and bounded parallel execution."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-remediation-deadline-cache-guard-")
import datetime
import hashlib
import threading
from unittest import mock
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard import reliability

_EXPIRED_DEADLINE = 0.0
_TTL_AGO_S = reliability._REMEDIATION_CACHE_TTL_S + 60
_RESOURCE = "guard-resource"
_REASON = "same failure"
_FIELDS = {"reachable": False, "reason": _REASON, "timed_out": True}


def _guard_cached_login_is_not_reused():
    db = reliability._remediation_db()
    legacy = hashlib.sha256(f"lane|{_RESOURCE}|{_REASON}".encode()).hexdigest()[:24]
    now = datetime.datetime.now(datetime.timezone.utc)
    db.execute("INSERT OR REPLACE INTO lane_remediation VALUES (?,?,?,?,?,?,?)",
               (legacy, "lane", _RESOURCE, "login", "login", "login", now.isoformat(timespec="seconds")))
    db.commit()
    assert legacy != reliability._remediation_signature("lane", _RESOURCE, _REASON, "timeout")
    assert reliability._remediation_failure_class(_FIELDS) == "timeout"
    assert reliability._remediation_signature("lane", _RESOURCE, _REASON, "timeout") != reliability._remediation_signature(
        "lane", _RESOURCE, _REASON, "auth")
    sig = reliability._remediation_signature("lane", _RESOURCE, _REASON, "timeout")
    expired = now - datetime.timedelta(seconds=_TTL_AGO_S)
    db.execute("INSERT OR REPLACE INTO lane_remediation VALUES (?,?,?,?,?,?,?)",
               (sig, "lane", _RESOURCE, "login", "login", "login", expired.isoformat(timespec="seconds")))
    db.commit()
    with mock.patch.object(reliability._execution_accessors, "resolve_call", return_value={"parsed": {
        "issue": "timeout", "fix": "check reachability", "command": ""}}) as call:
        result = reliability._classify_remediation("lane", _RESOURCE, _REASON, model="stub", fields=_FIELDS)
    assert result["issue"] == "timeout" and not result["cached"]
    assert "failure class: timeout" in call.call_args.args[1]
    assert "Never recommend login solely for a timeout" in call.call_args.kwargs["system"]


def _guard_remediation_deadline():
    release = threading.Event()
    def blocked_until_release(*args, release_event=release):
        assert release_event.wait(scaled_test_hang_guard_seconds())
        return {"issue": "done", "fix": "done", "command": "", "cached": False}

    def blocked(*args):
        entered.wait(timeout=scaled_test_hang_guard_seconds())
        assert release.wait(scaled_test_hang_guard_seconds())
        return {"issue": "done", "fix": "done", "command": "", "cached": False}

    sweep = {"lanes": {"first": _FIELDS, "second": _FIELDS}, "metered": {}}
    try:
        with mock.patch.object(reliability, "_classify_remediation", side_effect=blocked_until_release):
            actions = reliability.remediate(sweep, deadline=_EXPIRED_DEADLINE)
            assert len(actions) == len(sweep["lanes"])
            assert all(action["timed_out"] for action in actions)
    finally:
        release.set()

    entered = threading.Barrier(len(sweep["lanes"]) + 1)
    release = threading.Event()
    result = []
    with mock.patch.object(reliability, "_classify_remediation", side_effect=blocked):
        worker = threading.Thread(target=lambda: result.extend(reliability.remediate(sweep)))
        worker.start()
        try:
            entered.wait(timeout=scaled_test_hang_guard_seconds())
            assert not result
        finally:
            release.set()
            worker.join(scaled_test_hang_guard_seconds())
    assert not worker.is_alive()
    assert len(result) == len(sweep["lanes"])


if __name__ == "__main__":
    _guard_cached_login_is_not_reused()
    _guard_remediation_deadline()
    print("OK test_remediation_deadline_cache_guard")
