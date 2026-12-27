"""Completed sweeps signal failed resources in both output formats."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-reliability-exit-")

import contextlib
import io
import json
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard import reliability

TEST_MCP_SHORT_DEADLINE_S = 0.2


def test_reliability_failed_resource_exit_codes():
    estimate = {"n_lanes": 1, "n_metered": 1, "metered_cost": 0, "rows": []}
    failures = []
    for group in ("lanes", "metered"):
        for json_mode in (False, True):
            result = {"lanes": {"lane": {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}, "partial": False}
            result[group]["failed"] = {"reachable": False, "reason": "probe failed", "causes": [{"kind": "failure", "source": "fixture", "reason": "probe failed"}], "model": "fixture"}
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
        result = {"lanes": {"lane": {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}, "partial": False}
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
        ({"lanes": {"lane": {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}, "causes": [{"kind": "unreviewed", "source": "fixture", "reason": "incomplete"}]}, "UNREVIEWED"),
        ({"lanes": {"lane": {"reachable": False, "reason": "failed", "causes": [{"kind": "failure", "source": "fixture", "reason": "failed"}]}}, "metered": {}, "partial": False}, "failed"),
        ({"lanes": {"lane": {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}, "partial": False}, "ok"),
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
    result = {"lanes": {"fixture": {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}, "partial": False}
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
    expected = [f"lane probe failed: RuntimeError: {probe_error}", f"health read failed: {read_error}"]
    write_reason = "health write failed; results were not persisted"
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
                assert causes == expected
            else:
                assert all(rendered.count(reason) == 1 for reason in expected)
        result = reliability.sweep(run=True)
        assert reliability.sweep_outcome(result, read_error=read_error) == "UNREVIEWED"
        api_causes = result["outcome_reasons"]
        assert api_causes == expected
        response = mcp_server.capability_health_operation({"run": True, "remediate": False})
        assert response["outcome"] == "UNREVIEWED"
        assert response["outcome_reasons"] == expected
        with patch.object(reliability, "_persist_health", return_value=False):
            for json_mode in (False, True):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    assert reliability.main(["--run"] + (["--json"] if json_mode else [])) == 1
                rendered = output.getvalue()
                assert rendered.index(probe_error) < rendered.index(read_error) < rendered.index("health write failed")
                if json_mode:
                    causes = json.loads(rendered)["outcome_reasons"]
                    assert causes == expected + [write_reason]
                else:
                    assert all(rendered.count(reason) == 1 for reason in expected + [write_reason])
            response = mcp_server.capability_health_operation({"run": True, "remediate": False})
            assert response["outcome_reasons"] == expected + [write_reason]


if __name__ == "__main__":
    test_probe_and_health_read_failures_are_reported_in_order()


def test_missing_target_and_probe_exception_accumulate_across_surfaces():
    from spendguard.interface import mcp_server
    from spendguard.platform import platform_accessors

    plan = {"lanes": [("fixture", None)], "metered": [("provider", None)]}
    estimate = {"n_lanes": 1, "n_metered": 1, "metered_cost": 0, "rows": []}
    with patch.object(reliability, "plan", return_value=plan), \
         patch.object(reliability, "sweep_estimate", return_value=estimate), \
         patch.object(platform_accessors, "resolve_probe", side_effect=RuntimeError("probe evidence")), \
         patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], None)), \
         patch.object(reliability, "_persist_health"), \
         patch.object(mcp_server, "_cached_health_reconciliation_lines", return_value=(None, None)):
        result = reliability.sweep(run=True)
        assert any("no probe target" in reason for reason in result["outcome_reasons"])
        assert any("probe evidence" in reason for reason in result["outcome_reasons"])
        for json_mode in (False, True):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                assert reliability.main(["--run"] + (["--json"] if json_mode else [])) == 1
            assert "no probe target" in output.getvalue() and "probe evidence" in output.getvalue()
        response = mcp_server.capability_health_operation({"run": True, "remediate": False})
        assert any("no probe target" in reason for reason in response["outcome_reasons"])
        assert any("probe evidence" in reason for reason in response["outcome_reasons"])


if __name__ == "__main__":
    test_missing_target_and_probe_exception_accumulate_across_surfaces()


def test_mcp_deadline_preserves_probe_exception():
    import threading
    from spendguard.interface import mcp_server
    from spendguard.platform import platform_accessors

    release = threading.Event()
    finished = threading.Event()
    plan = {"lanes": [("fixture", None)], "metered": []}
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}

    def blocked_read(*_args, **_kwargs):
        try:
            release.wait()
            return [], [], None
        finally:
            finished.set()

    try:
        with patch.object(reliability, "HEALTH_OVERALL_DEADLINE_S", TEST_MCP_SHORT_DEADLINE_S), \
             patch.object(mcp_server, "HEALTH_MCP_RESPONSE_RESERVE_S", 0), \
             patch.object(reliability, "plan", return_value=plan), \
             patch.object(reliability, "sweep_estimate", return_value=estimate), \
             patch.object(platform_accessors, "resolve_probe", side_effect=RuntimeError("probe evidence")), \
             patch.object(reliability, "_read_health_alert_snapshot", side_effect=blocked_read), \
             patch.object(reliability, "_persist_health"), \
             patch.object(mcp_server, "_cached_health_reconciliation_lines", return_value=(None, None)):
            response = mcp_server.capability_health_operation({"run": True, "remediate": False})
            assert any("probe evidence" in reason for reason in response["outcome_reasons"])
            assert any("deadline" in reason for reason in response["outcome_reasons"])
            release.set()
            assert finished.wait(scaled_test_hang_guard_seconds())
    finally:
        release.set()


if __name__ == "__main__":
    test_mcp_deadline_preserves_probe_exception()


def test_pairwise_outcome_sources_are_preserved_on_every_surface():
    import copy
    import itertools
    from spendguard.interface import mcp_server

    sources = ("resolution evidence", "no probe target", "lane exception evidence",
               "health read evidence", "deadline evidence")
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}
    for pair in itertools.combinations(sources, 2):
        causes = [{"kind": "failure" if reason == sources[2] else "unreviewed",
                   "source": "fixture", "reason": reason}
                  for reason in pair if reason != sources[3]]
        result = {"lanes": {"fixture": {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}, "causes": causes}
        read_error = sources[3] if sources[3] in pair else None
        expected_exit = 2 if sources[2] in pair else 1
        expected_outcome = "failed" if expected_exit == 2 else "UNREVIEWED"
        with patch.object(reliability, "sweep", side_effect=lambda result=result, **_kwargs: copy.deepcopy(result)), \
             patch.object(reliability, "sweep_estimate", return_value=estimate), \
             patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], read_error)), \
             patch.object(reliability, "_persist_health"), \
             patch.object(mcp_server, "_cached_health_reconciliation_lines", return_value=(None, None)):
            api = copy.deepcopy(result)
            reliability.sweep_outcome(api, read_error=read_error)
            assert api["outcome"] == expected_outcome and api["exit_code"] == expected_exit
            surfaces = [api["outcome_reasons"]]
            for json_mode in (False, True):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    assert reliability.main(["--run"] + (["--json"] if json_mode else [])) == expected_exit
                surfaces.append(json.loads(output.getvalue())["outcome_reasons"] if json_mode else output.getvalue())
            surfaces.append(mcp_server.capability_health_operation({"run": True, "remediate": False})["outcome_reasons"])
            expected = [reason for reason in pair if reason != sources[3]]
            if read_error:
                expected.append(f"health read failed: {read_error}")
            for rendered in surfaces:
                if isinstance(rendered, str):
                    rendered = rendered.split(f"{expected_outcome.upper()} — ", 1)[1].splitlines()[0].removesuffix(".").split("; ")
                assert rendered == expected



if __name__ == "__main__":
    test_pairwise_outcome_sources_are_preserved_on_every_surface()


def test_failed_sweep_text_renders_complete_reason():
    reason = "probe failure evidence " * 8 + "distinctive tail"
    result = {"lanes": {"fixture": {"reachable": False, "reason": reason, "causes": [{"kind": "failure", "source": "fixture", "reason": reason}]}}, "metered": {}, "partial": False}
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}
    output = io.StringIO()
    with patch.object(reliability, "sweep", return_value=result), \
         patch.object(reliability, "sweep_estimate", return_value=estimate), \
         patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], None)), \
         patch.object(reliability, "_persist_health"), contextlib.redirect_stdout(output):
        assert reliability.main(["--run"]) == 2
    assert reason in output.getvalue()


if __name__ == "__main__":
    test_failed_sweep_text_renders_complete_reason()


def test_mcp_sweep_abort_has_outcome_reason():
    from spendguard.interface import mcp_server
    with patch.object(reliability, "sweep", side_effect=RuntimeError("abort evidence")):
        response = mcp_server.capability_health_operation({"run": True, "remediate": False})
    assert any("abort evidence" in reason for reason in response["outcome_reasons"])


if __name__ == "__main__":
    test_mcp_sweep_abort_has_outcome_reason()


def test_mcp_deadline_preserves_health_failures_before_reconciliation():
    import threading
    from spendguard.interface import mcp_server

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    result = {"lanes": {"fixture": {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}, "partial": False}

    def blocked_reconciliation(reasons=None):
        entered.set()
        try:
            release.wait()
            return None, None
        finally:
            finished.set()

    try:
        with patch.object(reliability, "HEALTH_OVERALL_DEADLINE_S", TEST_MCP_SHORT_DEADLINE_S), \
             patch.object(mcp_server, "HEALTH_MCP_RESPONSE_RESERVE_S", 0), \
             patch.object(reliability, "sweep", return_value=result), \
             patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], "read evidence")), \
             patch.object(reliability, "_persist_health", return_value=False), \
             patch.object(mcp_server, "_cached_health_reconciliation_lines", side_effect=blocked_reconciliation):
            response = mcp_server.capability_health_operation({"run": True, "remediate": False})
            assert entered.is_set()
            assert response["outcome_reasons"] == ["health read failed: read evidence",
                "health write failed; results were not persisted", "health operation deadline exceeded"]
    finally:
        release.set()
        assert finished.wait(scaled_test_hang_guard_seconds())


if __name__ == "__main__":
    test_mcp_deadline_preserves_health_failures_before_reconciliation()


def test_mcp_sweep_abort_retains_previously_observed_failure():
    from spendguard.interface import mcp_server

    def abort_after_failure(**kwargs):
        if kwargs.get("reasons") is not None:
            kwargs["reasons"].record_health_cause("failure", "probe", "earlier probe evidence")
        raise RuntimeError("abort evidence")

    with patch.object(reliability, "sweep", side_effect=abort_after_failure):
        response = mcp_server.capability_health_operation({"run": True, "remediate": False})
    assert response["outcome"] == "failed"
    assert response["outcome_reasons"] == ["earlier probe evidence", "health sweep internal error: RuntimeError('abort evidence')"]


if __name__ == "__main__":
    test_mcp_sweep_abort_retains_previously_observed_failure()


def test_reliability_text_status_matches_exit_for_all_outcomes():
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}
    scenarios = (
        ("OK", 0, {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}, [], False),
        ("WARN", 0, {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}, ["configuration warning"], False),
        ("FAILED", 2, {"reachable": False, "reason": "probe failed", "causes": [{"kind": "failure", "source": "fixture", "reason": "probe failed"}]}, [], False),
        ("UNREVIEWED", 1, {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}, [], True),
    )
    mismatches = []
    for status, expected_code, row, reasons, timeout in scenarios:
        result = {"lanes": {"lane": row.copy()}, "metered": {}, "causes": [
            {"kind": "warning", "source": "fixture", "reason": reason} for reason in reasons]}
        if row["reachable"] and not reasons and not timeout:
            result["causes"].append({"kind": "ok", "source": "fixture", "reason": "probe succeeded"})
        if not row["reachable"]:
            result["causes"].append({"kind": "failure", "source": "fixture", "reason": row["reason"]})
        actions = [{"kind": "lane", "resource": "lane", "issue": "deadline", "fix": "retry", "timed_out": True}] if timeout else []
        output = io.StringIO()
        with patch.object(reliability, "sweep_estimate", return_value=estimate), \
             patch.object(reliability, "sweep", return_value=result), \
             patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], None)), \
             patch.object(reliability, "_persist_health"), \
             patch.object(reliability, "remediate", return_value=actions), \
             patch("spendguard.analyze.measurement.measurement_accessors.resolve_refresh_lane_servability"), \
             contextlib.redirect_stdout(output):
            code = reliability.main(["--run", "--remediate"])
        if code != expected_code or status not in output.getvalue():
            mismatches.append((status, code, output.getvalue()))
        if status == "FAILED" and "UNREVIEWED" in output.getvalue():
            mismatches.append((status, "contradictory label", output.getvalue()))
        if timeout and "remediation" not in output.getvalue().lower():
            mismatches.append((status, "missing remediation reason", output.getvalue()))
    assert not mismatches, mismatches


if __name__ == "__main__":
    test_reliability_text_status_matches_exit_for_all_outcomes()
