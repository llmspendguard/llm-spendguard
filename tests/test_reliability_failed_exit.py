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
