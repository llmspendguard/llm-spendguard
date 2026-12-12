"""Offline gate coverage and affirmative exact-model route regression."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-exact-route-offline-gate-report-")
from unittest.mock import patch


def verify_exact_route_offline_gate_report():
    from spendguard import reliability
    from spendguard.analyze.measurement import exact_route_gate_report as route_gates
    from spendguard.analyze.measurement import lane_servability, model_route_report
    from spendguard.generate.execution import adapters

    lane, provider, model = "fixture-lane", "fixture-provider", "fixture-model"
    observations = {"served": [model], "detail": {model: {"recent_ok": 1}}}
    with (patch.object(adapters, "_LANES", {provider: (lane, None)}),
          patch.object(adapters, "_executor", return_value=lane),
          patch("importlib.import_module"),
          patch.object(adapters, "_lane_cooling", return_value=False),
          patch.object(adapters, "_lane_model_cooling", return_value=False),
          patch.object(reliability, "health_reds", return_value=[]),
          patch.object(route_gates, "_recorded_route_auth", return_value=True),
          patch.object(route_gates, "_offline_route_headroom", return_value=True),
          patch.object(model_route_report, "_exact_route_active_mark", return_value=None),
          patch.object(lane_servability, "observed_lane_models", return_value=observations)):
        route = model_route_report._route_lane_evidence(lane, provider, model)
        assert route["verdict"] == "served"
        assert route["selection_exclusion"] is None
        assert set(route["gates"]["state"]) == set(adapters._exact_lane_state_gates())
        assert all(item["status"] == "pass" for item in route["gates"]["state"].values())
        assert route["conditions"]
        with patch.object(route_gates, "_recorded_route_auth", return_value=None):
            route = model_route_report._route_lane_evidence(lane, provider, model)
            assert route["selection_exclusion"] is None and "auth" in route["conditions"]
        with patch.object(reliability, "health_reds", side_effect=OSError("unreadable")):
            route = model_route_report._route_lane_evidence(lane, provider, model)
            assert route["verdict"] == "unavailable"
            assert route["gates"]["state"]["health"]["error_class"] == "OSError"
        with patch.object(reliability, "health_reds", return_value=[{"kind": "lane", "resource": lane}]):
            route = model_route_report._route_lane_evidence(lane, provider, model)
            assert route["selection_exclusion"] == "health"
            with patch.object(route_gates, "_recorded_route_auth", side_effect=OSError("unreadable")):
                route = model_route_report._route_lane_evidence(lane, provider, model)
                assert route["selection_exclusion"] == "health" and route["verdict"] == "rejected"
        with patch.object(adapters, "_lane_model_cooling", side_effect=OSError("cooling")):
            route = model_route_report._route_lane_evidence(lane, provider, model)
            assert route["verdict"] == "unavailable"
            assert route["gates"]["state"]["cooling"]["error_class"] == "OSError"
        with patch.object(adapters, "_lane_cooling", side_effect=OSError("lane cooldown")):
            route = model_route_report._route_lane_evidence(lane, provider, model)
            assert route["verdict"] == "unavailable"
            assert route["gates"]["state"]["lane-cooling"]["error_class"] == "OSError"
        with patch.object(adapters, "_executor", side_effect=OSError("executor")):
            route = model_route_report._route_lane_evidence(lane, provider, model)
            assert route["gates"]["state"]["executor-disabled"]["status"] == "unknown"
        with patch.object(model_route_report, "_exact_route_active_mark", return_value={"status": "unavailable", "error_class": "OSError"}):
            route = model_route_report._route_lane_evidence(lane, provider, model)
            assert route["gates"]["state"]["marked-unserved"]["status"] == "unknown"
        with patch.object(model_route_report, "_exact_route_active_mark", return_value={"lane": lane, "status": "measured", "verdict": "rejected"}), \
                patch.object(lane_servability, "observed_lane_models", return_value={"detail": {model: {"total_ok": 1}}}):
            route = model_route_report._route_lane_evidence(lane, provider, model)
            assert route["total_ok"] == 1 and route["verdict"] == "rejected"
        with patch.object(reliability, "health_reds", return_value=[{"kind": "lane", "resource": lane}]), \
                patch.object(lane_servability, "observed_lane_models", return_value={"status": "unavailable", "error_class": "OSError"}):
            route = model_route_report._route_lane_evidence(lane, provider, model)
            assert route["verdict"] == "rejected" and route["selection_exclusion"] == "health"
    print("[OK] offline route affirms passing gates, names conditions and detects read failures")


def verify_read_only_health_does_not_prune_or_hide_errors():
    from spendguard.analyze.measurement import health_read_only, reliability

    row = ("fixture", "lane", "reason", "fix", "command", "event", "timestamp", "failure")
    with (patch.object(health_read_only, "_read_health_red_rows", return_value=[row]),
          patch.object(health_read_only, "_health_red_is_superseded", return_value="recovered"),
          patch.object(reliability, "_prune_superseded_lane_health") as prune):
        assert reliability.health_reds(read_only=True) == []
        prune.assert_not_called()
    with patch.object(health_read_only, "_read_health_red_rows", side_effect=OSError("read")):
        try:
            reliability.health_reds(read_only=True)
        except OSError:
            pass
        else:
            raise AssertionError("read-only health hid a read error")
    from spendguard.platform import lanes
    with patch.object(lanes, "_probe_cache_path") as probe_path:
        probe_path.return_value.read_text.return_value = "{invalid"
        assert lanes._last_probe_ok("fixture") == (False, "")
        try:
            lanes._last_probe_ok("fixture", strict=True)
        except ValueError:
            pass
        else:
            raise AssertionError("strict recorded probe hid invalid evidence")
    print("[OK] read-only health avoids pruning and propagates read errors")


if __name__ == "__main__":
    verify_exact_route_offline_gate_report()
    verify_read_only_health_does_not_prune_or_hide_errors()


def verify_historical_service_summary():
    from spendguard.analyze.measurement import model_route_report as report

    metered = {"status": "measured", "served": "served", "priced": True, "credentials": {"armed": True}}
    lane = {"lane": "fixture-lane", "status": "measured", "verdict": "rejected", "total_ok": 0,
            "selection_exclusion": "lane-cooling"}
    assert report._summarize_exact_route_evidence([lane], metered) == "no lane has served this model; metered only (billed)"
    lane["total_ok"] = 1
    assert report._summarize_exact_route_evidence([lane], metered) == "served before, not admitted now: fixture-lane: lane-cooling; metered serves it (billed)"
    print("[OK] metered summary distinguishes never served and currently rejected history")


if __name__ == "__main__":
    verify_historical_service_summary()
