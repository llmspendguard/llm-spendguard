"""Observed lane failures and legacy rows retain honest health outcomes."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-observed-lane-")
from _pytest_fixture_bridge import run_pytest_style
import threading
import time
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds
from spendguard import reliability
DEADLINE_SECONDS = 5.0
DEADLINE_REASON = "overall deadline exceeded"


def test_unfinished_lane_worker_preserves_typed_failure():
    from types import SimpleNamespace
    from spendguard.platform import lanes

    release = threading.Event()
    finished = threading.Event()
    failure = "observed lane failure"
    def blocked_probe(*args, **kwargs):
        return {"error": failure}
    def blocked_cache(*args):
        try:
            assert release.wait(scaled_test_hang_guard_seconds())
        finally:
            finished.set()

    try:
        with patch.object(reliability, "plan", return_value={"metered": [], "lanes": [("fixture", None)]}), \
             patch.object(reliability, "sweep_estimate", return_value={}), \
             patch.object(lanes, "_lane_mods", return_value={"fixture": SimpleNamespace(run_prompt=blocked_probe)}), \
             patch.object(lanes, "lanes_status", return_value={"lanes": [{"lane": "fixture", "enabled": True}]}), \
             patch.object(lanes, "_record_probe", side_effect=blocked_cache):
            result = reliability.sweep(run=True, deadline=time.monotonic() + DEADLINE_SECONDS)
        assert result["outcome"] == "failed" and result["partial"]
        assert result["outcome_reasons"] == [failure, DEADLINE_REASON]
    finally:
        release.set()
        assert finished.wait(scaled_test_hang_guard_seconds())


def test_legacy_health_rows_without_causes_are_unreviewed():
    for reachable, causes in ((True, None), (False, [])):
        row = {"reachable": reachable, "reason": "legacy evidence"}
        if causes is not None:
            row["causes"] = causes
        result = {"lanes": {"fixture": row}, "metered": {}}
        assert reliability.sweep_outcome(result) == "UNREVIEWED"
        assert result["partial"]
        assert result["causes"][0]["kind"] == "unreviewed"


def test_legacy_rows_display_unreviewed():
    import contextlib
    import io
    result = {"lanes": {"legacy-lane": {"reachable": True}},
              "metered": {"legacy-provider": {"reachable": False, "model": "model", "reason": "legacy evidence"}}}
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        reliability._print_reliability_sweep_results(result)
    rendered = output.getvalue()
    assert rendered.count("UNREVIEWED") == 2
    assert "LIVE" not in rendered and "🔴" not in rendered


if __name__ == "__main__":
    run_pytest_style(globals())
