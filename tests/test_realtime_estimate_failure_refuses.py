"""Realtime cost-estimation failures must refuse before the provider is called."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-realtime-estimate-failure-")

import os
from unittest.mock import patch

from spendguard import gate, pricing


class RealtimeEstimatorCrash(RuntimeError):
    pass


def realtime_estimator_crash(*args, **kwargs):
    raise RealtimeEstimatorCrash("estimator failed")


def test_realtime_estimator_refused_and_force_recorded():
    for forced in (False, True):
        events = []
        with patch.dict(os.environ, {"GATE_FORCE": "1" if forced else "0"}), \
             patch.object(gate, "_log", side_effect=events.append):
            try:
                gate._rt_precheck_guard(realtime_estimator_crash, {})
            except gate.SpendGateRefused as error:
                assert not forced
                assert "RealtimeEstimatorCrash: estimator failed" in str(error)
            else:
                assert forced
        assert events[-1]["decision"] == ("estimate_unavailable_override" if forced else "estimate_unavailable_refused")
        assert events[-1]["kind"] == "realtime"


def test_realtime_pricing_failure_refused():
    with patch.dict(os.environ, {"GATE_FORCE": "0"}), \
         patch.object(pricing, "realtime_cost", side_effect=RealtimeEstimatorCrash("estimator failed")), \
         patch.object(gate, "_log") as logged:
        try:
            gate._rt_precheck_guard(lambda kw: ("model", 1, 1), {})
        except gate.SpendGateRefused as error:
            assert "RealtimeEstimatorCrash: estimator failed" in str(error)
        else:
            raise AssertionError("pricing failure admitted")
        assert logged.call_args.args[0]["decision"] == "estimate_unavailable_refused"


def test_unit_estimator_failure_refused_and_force_recorded():
    for forced in (False, True):
        events = []
        called = []
        def provider(*args, called=called, **kwargs):
            called.append(True)
            return object()
        with patch.dict(os.environ, {"GATE_FORCE": "1" if forced else "0", "GATE_DISABLE": "0"}), \
             patch.object(gate, "_log", side_effect=events.append):
            wrapped = gate._wrap_rt_units(provider, realtime_estimator_crash, lambda *args: None, False)
            try:
                wrapped(object())
            except gate.SpendGateRefused as error:
                assert not forced
                assert "RealtimeEstimatorCrash: estimator failed" in str(error)
            else:
                assert forced
        assert bool(called) == forced
        assert events[-1]["decision"] == ("estimate_unavailable_override" if forced else "estimate_unavailable_refused")


def test_realtime_cap_check_failure_refused():
    from spendguard.manage.admission import bulkgate
    with patch.dict(os.environ, {"GATE_FORCE": "0"}), \
         patch.object(gate, "_autotune"), \
         patch.object(pricing, "realtime_cost", return_value=0.0), \
         patch.object(bulkgate, "check_realtime", side_effect=RealtimeEstimatorCrash("cap check failed")), \
         patch.object(gate, "_log") as logged:
        try:
            gate._rt_precheck_guard(lambda kw: ("model", 1, 1), {})
        except gate.SpendGateRefused as error:
            assert "RealtimeEstimatorCrash: cap check failed" in str(error)
        else:
            raise AssertionError("cap check failure admitted")
        assert logged.call_args.args[0]["decision"] == "estimate_unavailable_refused"


def test_completed_call_accounting_remains_fail_open():
    result = object()
    with patch.object(gate, "_rt_account", side_effect=RealtimeEstimatorCrash("accounting failed")):
        assert gate._account_failopen(result, "model", {}, None, None, 0, False) is result


if __name__ == "__main__":
    test_realtime_estimator_refused_and_force_recorded()
    test_realtime_pricing_failure_refused()
    test_unit_estimator_failure_refused_and_force_recorded()
    test_realtime_cap_check_failure_refused()
    test_completed_call_accounting_remains_fail_open()
