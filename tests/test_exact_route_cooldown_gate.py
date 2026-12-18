"""A positive historical outcome does not override dispatch's active cooldown."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-exact-route-cooldown-gate-")
from unittest.mock import patch


def verify_exact_route_cooldown_gate():
    from spendguard.analyze.measurement import exact_route_gate_report, lane_servability, model_route_report, reliability
    from spendguard.generate.execution import adapters

    lane, provider, model = "cooldown-test-lane", "cooldown-test-provider", "cooldown-test-model"
    observation = {"status": "measured", "served": [model], "rejected": [], "detail": {model: {"recent_ok": 1}}}
    metered = {"status": "measured", "served": "stale", "priced": False, "credentials": {"armed": False}}
    with (patch.object(model_route_report, "_exact_route_active_mark", return_value=None),
          patch.object(lane_servability, "observed_lane_models", return_value=observation),
          patch.object(adapters, "_LANES", {provider: (lane, "lane_health")}),
          patch.object(adapters, "_executor", return_value="pool"),
          patch.object(adapters, "_lane_model_cooling", return_value=True),
          patch.object(reliability, "health_reds", return_value=[]),
          patch.object(exact_route_gate_report, "_recorded_route_auth", return_value=None),
          patch.object(exact_route_gate_report, "_offline_route_headroom", return_value=None)):
        evidence = model_route_report._route_lane_evidence(lane, provider, model)
        assert evidence["selection_exclusion"] == "cooling", evidence
        assert "$0 routes" not in model_route_report._summarize_exact_route_evidence([evidence], metered)
        with patch.object(adapters, "_lane_model_cooling", return_value=False):
            evidence = model_route_report._route_lane_evidence(lane, provider, model)
        assert evidence["gates"]["request_dependent"]
        assert evidence["selection_exclusion"] is None
        assert "$0 routes" in model_route_report._summarize_exact_route_evidence([evidence], metered)
    print("[OK] exact-route cooldown excludes historical success; unevaluated gates are conditions")


if __name__ == "__main__":
    verify_exact_route_cooldown_gate()
