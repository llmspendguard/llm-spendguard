"""Completed sweeps signal failed resources in both output formats."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-reliability-exit-")

import contextlib
import io
import json
from unittest.mock import patch

from spendguard import reliability


def test_reliability_failed_resource_exit_codes():
    estimate = {"n_lanes": 1, "n_metered": 1, "metered_cost": 0, "rows": []}
    failures = []
    for group in ("lanes", "metered"):
        for json_mode in (False, True):
            result = {"lanes": {"lane": {"reachable": True}}, "metered": {}, "partial": False}
            result[group]["failed"] = {"reachable": False, "reason": "probe failed", "model": "fixture"}
            args = ["--run"] + (["--json"] if json_mode else [])
            with patch.object(reliability, "sweep_estimate", return_value=estimate), \
                 patch.object(reliability, "sweep", return_value=result), \
                 patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], None)), \
                 patch.object(reliability, "_persist_health"), \
                 contextlib.redirect_stdout(io.StringIO()):
                code = reliability.main(args)
            if code != 2:
                failures.append((group, json_mode, code))
    assert not failures, failures


def test_reliability_health_write_failure_is_unreviewed():
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}
    for json_mode, remediate in ((False, False), (False, True), (True, False)):
        result = {"lanes": {"lane": {"reachable": True}}, "metered": {}, "partial": False}
        args = ["--run"] + (["--json"] if json_mode else []) + (["--remediate"] if remediate else [])
        with patch.object(reliability, "sweep_estimate", return_value=estimate), \
             patch.object(reliability, "sweep", return_value=result), \
             patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], None)), \
             patch.object(reliability, "remediate", return_value=[]), \
             patch("spendguard.analyze.measurement.measurement_accessors.resolve_refresh_lane_servability"), \
             patch.object(reliability, "_health_db", side_effect=OSError("health storage unavailable")), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = reliability.main(args)
        assert code == 1
        if json_mode:
            response = json.loads(output.getvalue())
            assert response["outcome"] == "UNREVIEWED"
            assert response["health_write_error"]
        else:
            assert "UNREVIEWED" in output.getvalue()
            assert "health write failed" in output.getvalue()
            assert "ALL HEALTHY" not in output.getvalue()


if __name__ == "__main__":
    test_reliability_failed_resource_exit_codes()
    test_reliability_health_write_failure_is_unreviewed()


def test_reliability_setup_failure_is_unreviewed_in_both_modes():
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}
    for json_mode in (False, True):
        output = io.StringIO()
        with patch.object(reliability, "plan", side_effect=OSError("setup evidence")), \
             patch.object(reliability, "sweep_estimate", return_value=estimate), \
             patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], None)), \
             patch.object(reliability, "_persist_health") as persist, \
             contextlib.redirect_stdout(output):
            assert reliability.main(["--run"] + (["--json"] if json_mode else [])) == 1
        persist.assert_not_called()
        result = output.getvalue()
        assert "UNREVIEWED" in result and "setup evidence" in result
        if json_mode:
            assert json.loads(result)["outcome"] == "UNREVIEWED"


def test_reliability_estimate_setup_failure_is_json():
    output = io.StringIO()
    with patch.object(reliability, "plan", side_effect=OSError("estimate setup evidence")), \
         contextlib.redirect_stdout(output):
        assert reliability.main(["--json"]) == 1
    result = json.loads(output.getvalue())
    assert result["outcome"] == "UNREVIEWED" and "estimate setup evidence" in result["setup_error"]


if __name__ == "__main__":
    test_reliability_setup_failure_is_unreviewed_in_both_modes()
    test_reliability_estimate_setup_failure_is_json()


def test_sweep_outcome_is_shared_with_api_and_cli():
    cases = [
        ({"lanes": {}, "metered": {}, "partial": False}, "UNREVIEWED"),
        ({"lanes": {"lane": {"reachable": True}}, "metered": {}, "partial": True}, "UNREVIEWED"),
        ({"lanes": {"lane": {"reachable": False, "reason": "failed"}}, "metered": {}, "partial": False}, "failed"),
        ({"lanes": {"lane": {"reachable": True}}, "metered": {}, "partial": False}, "ok"),
    ]
    for result, outcome in cases:
        assert reliability.sweep_outcome(result) == outcome
        output = io.StringIO()
        with patch.object(reliability, "sweep", return_value=dict(result)), \
             patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], None)), \
             patch.object(reliability, "_persist_health"), contextlib.redirect_stdout(output):
            code = reliability.main(["--run", "--json"])
        assert json.loads(output.getvalue())["outcome"] == outcome
        assert code == {"UNREVIEWED": 1, "failed": 2, "ok": 0}[outcome]


if __name__ == "__main__":
    test_sweep_outcome_is_shared_with_api_and_cli()


def test_probe_resolution_exception_is_unreviewed_on_all_surfaces():
    from spendguard.interface import mcp_server
    from spendguard.platform import platform_accessors
    plan = {"lanes": [("fixture", None)], "metered": []}
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}
    with patch.object(reliability, "plan", return_value=plan), \
         patch.object(reliability, "sweep_estimate", return_value=estimate), \
         patch.object(platform_accessors, "resolve_probe", side_effect=RuntimeError("probe resolution evidence")), \
         patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], None)), \
         patch.object(reliability, "_persist_health"), \
         patch.object(mcp_server, "_cached_health_reconciliation_lines", return_value=(None, None)):
        result = reliability.sweep(run=True)
        assert result["outcome"] == reliability.sweep_outcome(result) == "UNREVIEWED"
        assert "probe resolution evidence" in result["partial_reason"]
        for json_mode in (False, True):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                assert reliability.main(["--run"] + (["--json"] if json_mode else [])) == 1
            assert "UNREVIEWED" in output.getvalue() and "probe resolution evidence" in output.getvalue()
        response = mcp_server.capability_health_operation({"run": True, "remediate": False})
        assert response["outcome"] == "UNREVIEWED" and "probe resolution evidence" in response["partial_reason"]


def test_mcp_health_read_failure_matches_cli_outcome():
    from spendguard.interface import mcp_server
    result = {"lanes": {"fixture": {"reachable": True}}, "metered": {}, "partial": False}
    with patch.object(reliability, "sweep", return_value=result), \
         patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], "health read evidence")), \
         patch.object(reliability, "_persist_health"), \
         patch.object(mcp_server, "_cached_health_reconciliation_lines", return_value=(None, None)):
        response = mcp_server.capability_health_operation({"run": True, "remediate": False})
    assert response["outcome"] == "UNREVIEWED"
    assert "health read evidence" in response["health_read_error"]


if __name__ == "__main__":
    test_probe_resolution_exception_is_unreviewed_on_all_surfaces()
    test_mcp_health_read_failure_matches_cli_outcome()


def test_probe_and_health_read_failures_are_reported_in_order():
    from spendguard.interface import mcp_server
    from spendguard.platform import platform_accessors

    plan = {"lanes": [("fixture", None)], "metered": []}
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}
    probe_error = "probe resolution evidence"
    read_error = "health read evidence"
    with patch.object(reliability, "plan", return_value=plan), \
         patch.object(reliability, "sweep_estimate", return_value=estimate), \
         patch.object(platform_accessors, "resolve_probe", side_effect=RuntimeError(probe_error)), \
         patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], read_error)), \
         patch.object(reliability, "_persist_health"), \
         patch.object(mcp_server, "_cached_health_reconciliation_lines", return_value=(None, None)):
        for json_mode in (False, True):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                assert reliability.main(["--run"] + (["--json"] if json_mode else [])) == 1
            rendered = output.getvalue()
            assert probe_error in rendered and read_error in rendered
            assert rendered.index(probe_error) < rendered.index(read_error)
            if json_mode:
                causes = json.loads(rendered)["outcome_reasons"]
                assert probe_error in causes[0] and read_error in causes[1]
        result = reliability.sweep(run=True)
        assert reliability.sweep_outcome(result, read_error=read_error) == "UNREVIEWED"
        api_causes = result["outcome_reasons"]
        assert probe_error in api_causes[0] and read_error in api_causes[1]
        response = mcp_server.capability_health_operation({"run": True, "remediate": False})
        assert response["outcome"] == "UNREVIEWED"
        assert probe_error in response["outcome_reasons"][0]
        assert read_error in response["outcome_reasons"][1]
        with patch.object(reliability, "_persist_health", return_value=False):
            for json_mode in (False, True):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    assert reliability.main(["--run"] + (["--json"] if json_mode else [])) == 1
                rendered = output.getvalue()
                assert rendered.index(probe_error) < rendered.index(read_error) < rendered.index("health write failed")
                if json_mode:
                    causes = json.loads(rendered)["outcome_reasons"]
                    assert len(causes) == 3 and "health write failed" in causes[2]
            response = mcp_server.capability_health_operation({"run": True, "remediate": False})
            assert len(response["outcome_reasons"]) == 3
            assert "health write failed" in response["outcome_reasons"][2]


if __name__ == "__main__":
    test_probe_and_health_read_failures_are_reported_in_order()
