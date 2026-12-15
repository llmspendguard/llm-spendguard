"""Regression cases for exact-route evidence and unchecked catalogues."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-exact-route-recent-provenance-")
import os
import sys
from unittest.mock import patch

from _pytest_fixture_bridge import (run_owned_route_child, require_owned_route_child_home,
                                    verify_route_child_rejects_unowned_home)


def recorded_route_gate_fixture(lane, provider, model, marked, mark_error=None):
    from spendguard.generate.execution.adapters import _exact_lane_state_gates

    state = _exact_lane_state_gates(enabled=True, marked_unserved=marked, model_cooling=False, lane_cooling=False,
                                    health=True, auth=True, headroom=True)
    if mark_error:
        state["marked-unserved"]["error_class"] = mark_error
    return {"gates": {"state": state}, "selection_exclusion": ("marked-unserved: unavailable" if mark_error else None)}


@patch("spendguard.analyze.measurement.exact_route_gate_report._exact_route_gate_evidence", side_effect=recorded_route_gate_fixture)
def verify_exact_route_recent_provenance(_gate_mock):
    from spendguard import calls
    from spendguard.analyze.measurement import model_route_report as report
    from spendguard.analyze.measurement import lane_servability

    lane, model = "route-proof-lane", "route-proof-model"
    calls.record_call(provider=lane, model=model, kind="realtime", cost=0, executor="", outcome="ok")
    calls.record_call(provider=lane, model=model, kind="subscription", cost=0, executor="", outcome="ok")
    calls.record_call(provider=lane, model=model, kind="realtime", cost=0, executor=lane, outcome="ok")
    with patch.object(report, "_route_lane_evidence", wraps=report._route_lane_evidence):
        assert report._route_lane_evidence(lane, lane, model)["verdict"] == "never_observed"
    calls.record_call(provider=lane, model=model, kind="subscription", cost=0, executor=lane, outcome="ok")
    assert report._route_lane_evidence(lane, lane, model)["verdict"] == "served"
    observation = {"status": "measured", "served": [], "rejected": [model], "asof": "then",
                   "detail": {model: {"recent_ok": 0, "recent_fail": 20, "total_ok": 50}}}
    with patch.object(lane_servability, "observed_lane_models", return_value=observation):
        assert report._route_lane_evidence(lane, lane, model)["verdict"] == "rejected"
        observation["rejected"] = []
        assert report._route_lane_evidence(lane, lane, model)["verdict"] == "observed-failures-inconclusive"
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    marks = {model: now.isoformat()}
    with patch.object(report, "_strict_servability_mark_times", return_value=marks):
        active = report._route_lane_evidence(lane, lane, model)
        assert active["verdict"] == "rejected" and active["rejection_expires_at"]
        marks[model] = (now - timedelta(days=365)).isoformat()
        assert report._route_lane_evidence(lane, lane, model)["verdict"] == "served"
    ready = {"status": "measured", "served": "served", "priced": True, "credentials": {"armed": True}}
    unknown = [{"lane": lane, "status": "measured", "verdict": "never_observed"}]
    summary = report._summarize_exact_route_evidence(unknown, ready)
    assert "metered" in summary and "unknown" in summary and "only" not in summary
    unknown[0]["verdict"] = "rejected"
    unknown[0]["total_ok"] = 0
    assert "metered only" in report._summarize_exact_route_evidence(unknown, ready)
    metered = {"status": "measured", "served": "unchecked", "priced": True, "credentials": {"armed": True}}
    assert "unknown" in report._summarize_exact_route_evidence([], metered)
    metered["served"] = "stale"
    assert "unknown" in report._summarize_exact_route_evidence(
        [{"lane": lane, "status": "measured", "verdict": "observed-failures-inconclusive"}], metered)


@patch("spendguard.analyze.measurement.exact_route_gate_report._exact_route_gate_evidence", side_effect=recorded_route_gate_fixture)
def verify_exact_route_read_regressions(case, _gate_mock):
    from pathlib import Path
    from spendguard import calls
    from spendguard.analyze.measurement import model_route_report as report
    from spendguard.store.reference_data import catalog
    from spendguard.store.spend_search import ledger_read_accessors

    lane, model = "read-regression-lane", "read-regression-model"
    if case == "catalog":
        calls.record_call(provider=lane, model=model, kind="subscription", cost=0, executor=lane, outcome="ok")
        assert report._route_lane_evidence(lane, lane, model)["verdict"] == "served"
        Path(catalog.CATALOG_CACHE).write_text("invalid json")
        result = report._route_lane_evidence(lane, lane, model)
        assert result["verdict"] == "unavailable" and result["gates"]["state"]["marked-unserved"]["error_class"] == "JSONDecodeError", result
        Path(catalog.CATALOG_CACHE).write_text("null")
        result = report._route_lane_evidence(lane, lane, model)
        assert result["verdict"] == "unavailable" and result["gates"]["state"]["marked-unserved"]["error_class"] == "ValueError", result
        with patch("builtins.open", side_effect=PermissionError("read")):
            result = report._route_lane_evidence(lane, lane, model)
            assert result["verdict"] == "unavailable" and result["gates"]["state"]["marked-unserved"]["error_class"] == "PermissionError", result
    elif case == "ledger":
        with patch.object(ledger_read_accessors, "resolve_read_call_lane_outcomes", side_effect=OSError("read")):
            assert calls.lane_model_outcomes(lane) == {}
            result = report._route_lane_evidence(lane, lane, model)
            assert result["status"] == "unavailable" and result["error_class"] == "OSError", result
    elif case == "non_attempt":
        for outcome in ("gate_refused", ""):
            calls.record_call(provider=lane, model=model, kind="subscription", cost=0, executor=lane, outcome=outcome)
        result = report._route_lane_evidence(lane, lane, model)
        assert result["verdict"] == "never_observed", result
    else:
        raise AssertionError(f"unknown case: {case}")


if __name__ == "__main__":
    if os.environ.get("SPENDGUARD_RECENT_PROOF_CHILD"):
        require_owned_route_child_home()
        if os.environ.get("SPENDGUARD_ROUTE_READ_CASE"):
            verify_exact_route_read_regressions(os.environ["SPENDGUARD_ROUTE_READ_CASE"])
        else:
            verify_exact_route_recent_provenance()
            for case in ("ledger", "non_attempt", "catalog"):
                verify_exact_route_read_regressions(case)
        print("[OK] exact-route recent provenance and unchecked catalog")
    else:
        verify_route_child_rejects_unowned_home(__file__, [], {"SPENDGUARD_RECENT_PROOF_CHILD": "1"})
        os.environ["SPENDGUARD_RECENT_PROOF_CHILD"] = "1"
        sys.exit(run_owned_route_child(__file__, [], "spendguard-recent-proof-"))
