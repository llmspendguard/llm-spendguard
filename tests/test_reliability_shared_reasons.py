"""The sweep shares observed reasons across deadline-bounded workers."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reliability-boundaries-")
from unittest.mock import patch
from concurrent.futures import wait as wait_for_finished_probes
import contextlib
import io
import threading
import time
from _private_module_time import private_module_time
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard import reliability
from spendguard.platform import platform_accessors

DEADLINE_SECONDS = 5.0
PROBE_TIMEOUT_SECONDS = 10
FAILURE_REASON = "metered probe failed"
DEADLINE_REASON = "overall deadline exceeded"


def test_reliability_reasons_keep_observation_order_and_deduplicate():
    reasons = reliability.SweepReasonAccumulator()
    reasons.record_sweep_reason(FAILURE_REASON)
    reasons.record_sweep_reason(DEADLINE_REASON)
    reasons.record_sweep_reason(FAILURE_REASON)
    assert reasons.snapshot_sweep_reasons() == [FAILURE_REASON, DEADLINE_REASON]


def test_sweep_records_completed_metered_failure_before_lane_deadline():
    reasons = reliability.SweepReasonAccumulator()
    release = threading.Event()
    lane_entered = threading.Event()
    clock = [time.monotonic()]
    wait_count = [0]

    def wait_for_metered_then_lane(futures, timeout=None):
        wait_count[0] += 1
        if wait_count[0] == 1:
            finished, unfinished = wait_for_finished_probes(futures, timeout=scaled_test_hang_guard_seconds())
            assert not unfinished
            return finished, unfinished
        assert lane_entered.wait(scaled_test_hang_guard_seconds())
        clock[0] += DEADLINE_SECONDS
        return set(), set(futures)

    def blocked_lane_probe(**kwargs):
        lane_entered.set()
        assert release.wait(scaled_test_hang_guard_seconds())
        return []

    row = {"reachable": False, "reason": FAILURE_REASON, "timed_out": False}
    try:
        with patch.object(reliability, "plan", return_value={"metered": [("provider", "model")], "lanes": [("lane", "model")]}), \
             patch.object(reliability, "sweep_estimate", return_value={}), \
             patch.dict("sys.modules", {"anthropic": None, "openai": None}), \
             patch.object(reliability, "_probe_metered_one", return_value=("provider", row)), \
             patch.object(reliability, "time", private_module_time(reliability, monotonic=lambda: clock[0])), \
             patch("concurrent.futures.wait", side_effect=wait_for_metered_then_lane), \
             patch.object(platform_accessors, "resolve_register_consumer"), \
             patch.object(platform_accessors, "resolve_probe", side_effect=blocked_lane_probe):
            result = reliability.sweep(run=True, deadline=clock[0] + DEADLINE_SECONDS, reasons=reasons)
        assert result["outcome_reasons"] == [FAILURE_REASON, DEADLINE_REASON], result
        assert reasons.snapshot_sweep_reasons() == [FAILURE_REASON, DEADLINE_REASON]
    finally:
        release.set()


def test_metered_exception_survives_deadline_during_traceback_formatting():
    release = threading.Event()
    entered = threading.Event()
    clock = [time.monotonic()]

    def expire_after_traceback_entry(futures, timeout=None):
        assert entered.wait(scaled_test_hang_guard_seconds())
        clock[0] += DEADLINE_SECONDS
        return set(), set(futures)

    def blocked_traceback():
        entered.set()
        assert release.wait(scaled_test_hang_guard_seconds())
        return "formatted traceback"

    try:
        with patch.object(reliability, "plan", return_value={"metered": [("provider", "model")], "lanes": []}), \
             patch.object(reliability, "sweep_estimate", return_value={}), \
             patch.dict("sys.modules", {"anthropic": None, "openai": None}), \
             patch.object(platform_accessors, "resolve_register_consumer"), \
             patch.object(reliability._execution_accessors, "resolve_call", side_effect=TimeoutError("probe exception evidence")), \
             patch.object(reliability, "time", private_module_time(reliability, monotonic=lambda: clock[0])), \
             patch("concurrent.futures.wait", side_effect=expire_after_traceback_entry), \
             patch("traceback.format_exc", side_effect=blocked_traceback):
            result = reliability.sweep(run=True, deadline=clock[0] + DEADLINE_SECONDS)
            assert entered.is_set()
            assert "probe exception evidence" in result["outcome_reasons"][0]
            assert result["outcome_reasons"][1] == DEADLINE_REASON
    finally:
        release.set()


def test_metered_error_survives_deadline_during_failure_classification():
    release = threading.Event()
    entered = threading.Event()
    clock = [time.monotonic()]

    def expire_after_classification_entry(futures, timeout=None):
        assert entered.wait(scaled_test_hang_guard_seconds())
        clock[0] += DEADLINE_SECONDS
        return set(), set(futures)

    def blocked_classification(*_args):
        entered.set()
        assert release.wait(scaled_test_hang_guard_seconds())
        return "indeterminate"

    try:
        with patch.object(reliability, "plan", return_value={"metered": [("provider", "model")], "lanes": []}), \
             patch.object(reliability, "sweep_estimate", return_value={}), \
             patch.dict("sys.modules", {"anthropic": None, "openai": None}), \
             patch.object(platform_accessors, "resolve_register_consumer"), \
             patch.object(reliability._execution_accessors, "resolve_call", return_value={"error": FAILURE_REASON}), \
             patch.object(reliability, "time", private_module_time(reliability, monotonic=lambda: clock[0])), \
             patch("concurrent.futures.wait", side_effect=expire_after_classification_entry), \
             patch.object(reliability._execution_accessors, "resolve__exception_failure_kind", side_effect=blocked_classification):
            result = reliability.sweep(run=True, deadline=clock[0] + DEADLINE_SECONDS)
            assert entered.is_set()
            assert result["outcome_reasons"] == [FAILURE_REASON, DEADLINE_REASON], result
    finally:
        release.set()


def test_estimate_price_failure_is_preserved_in_sweep_reasons():
    from spendguard import pricing

    with patch.object(reliability, "plan", return_value={"metered": [("provider", "model")], "lanes": []}), \
         patch.object(pricing, "realtime_cost", side_effect=RuntimeError("pricing evidence")):
        result = reliability.sweep(run=False)
    assert result["outcome_reasons"] == ["probe estimate failed: RuntimeError: pricing evidence"]


def test_target_selection_fallback_failures_are_preserved():
    from spendguard import pricing
    from spendguard.manage.admission import admission_accessors
    from spendguard.store.reference_data import reference_data_accessors

    def target_plan():
        reliability._metered_target("provider")
        return {"metered": [], "lanes": []}

    with patch.object(reliability, "plan", side_effect=target_plan), \
         patch.object(reliability.config, "_cfg_get", return_value=None), \
         patch.object(admission_accessors, "resolve_configured_specs", side_effect=RuntimeError("configuration evidence")), \
         patch.object(reference_data_accessors, "resolve_live_model_ids", return_value=["model"]), \
         patch.object(reliability, "_probe_default", return_value=None), \
         patch.object(pricing, "price", side_effect=RuntimeError("target pricing evidence")):
        result = reliability.sweep(run=False)
    assert result["outcome_reasons"] == ["probe target configuration failed: RuntimeError: configuration evidence",
                                         "probe target pricing failed: RuntimeError: target pricing evidence"]


def test_text_cli_reports_remediation_failure_from_shared_collector():
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}
    result = {"lanes": {"lane": {"reachable": False, "reason": FAILURE_REASON}},
              "metered": {}, "partial": False}

    def observe_remediation(_result, deadline=None, reasons=None):
        if reasons is not None:
            reasons.record_sweep_reason("remediation failure evidence")
        return []

    with patch.object(reliability, "sweep_estimate", return_value=estimate), \
         patch.object(reliability, "sweep", return_value=result), \
         patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], None)), \
         patch.object(reliability, "_persist_health", return_value=True), \
         patch.object(reliability, "remediate", side_effect=observe_remediation), \
         patch("spendguard.analyze.measurement.measurement_accessors.resolve_refresh_lane_servability"), \
         contextlib.redirect_stdout(io.StringIO()) as output:
        reliability.main(["--run", "--remediate"])
    assert "remediation failure evidence" in output.getvalue()


def test_remediation_exception_is_visible_while_logging_blocks():
    from unittest.mock import Mock
    from spendguard import adapters, gate

    reasons = reliability.SweepReasonAccumulator()
    release = threading.Event()
    entered = threading.Event()
    database = Mock()
    database.execute.return_value.fetchone.return_value = None

    def finish_collection_after_logging_entry(futures, timeout=None):
        assert entered.wait(scaled_test_hang_guard_seconds())
        return set(), set(futures)

    def blocked_log(*args, **kwargs):
        entered.set()
        assert release.wait(scaled_test_hang_guard_seconds())

    result = {"lanes": {"lane": {"reachable": False, "reason": FAILURE_REASON}}, "metered": {}}
    try:
        with patch.object(reliability, "_remediation_db", return_value=database), \
             patch.object(reliability.config, "ledger_op", side_effect=lambda *args: contextlib.nullcontext(database)), \
             patch.object(adapters, "call", side_effect=RuntimeError("remediation exception evidence")), \
             patch.object(gate, "is_deliberate_stop", return_value=False), \
             patch("concurrent.futures.wait", side_effect=finish_collection_after_logging_entry), \
             patch("logging.Logger.exception", side_effect=blocked_log):
            reliability.remediate(result, model="model", reasons=reasons)
            assert entered.is_set()
            assert "remediation exception evidence" in reasons.snapshot_sweep_reasons()[0]
    finally:
        release.set()


def test_mcp_sweep_exception_is_visible_while_logging_blocks():
    from spendguard import mcp_server

    release = threading.Event()
    entered = threading.Event()

    def blocked_log(*args, **kwargs):
        entered.set()
        release.wait(PROBE_TIMEOUT_SECONDS)

    try:
        with patch.object(reliability, "sweep", side_effect=RuntimeError("sweep exception evidence")), \
             patch.object(reliability, "HEALTH_OVERALL_DEADLINE_S", DEADLINE_SECONDS), \
             patch.object(mcp_server, "HEALTH_MCP_RESPONSE_RESERVE_S", 0), \
             patch("logging.Logger.exception", side_effect=blocked_log):
            result = mcp_server._tool_health({})
            assert entered.is_set()
            assert "sweep exception evidence" in result["outcome_reasons"][0]
            assert result["outcome_reasons"][1] == "health operation deadline exceeded"
    finally:
        release.set()


def test_health_write_exception_keeps_underlying_cause():
    from spendguard import mcp_server

    result = {"lanes": {"lane": {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}, "partial": False}
    with patch.object(reliability, "sweep", return_value=result), \
         patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], None)), \
         patch.object(reliability, "_health_db", side_effect=OSError("storage exception evidence")), \
         patch.object(mcp_server, "_cached_health_reconciliation_lines", return_value=(None, None)):
        response = mcp_server._tool_health({"remediate": False})
    assert any("storage exception evidence" in reason for reason in response["outcome_reasons"])


def test_reconciliation_exception_survives_deadline_during_formatting():
    from spendguard import ledger_sync, mcp_server

    release = threading.Event()
    entered = threading.Event()

    class BlockingReconciliationError(Exception):
        def __str__(self):
            entered.set()
            release.wait(PROBE_TIMEOUT_SECONDS)
            return "reconciliation exception evidence"

    result = {"lanes": {"lane": {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}, "partial": False}
    try:
        with patch.object(reliability, "sweep", return_value=result), \
             patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], None)), \
             patch.object(reliability, "_persist_health", return_value=True), \
             patch.object(reliability, "HEALTH_OVERALL_DEADLINE_S", DEADLINE_SECONDS), \
             patch.object(mcp_server, "HEALTH_MCP_RESPONSE_RESERVE_S", 0), \
             patch.object(ledger_sync, "cached_batch_verdict", side_effect=BlockingReconciliationError("reconciliation exception evidence")):
            response = mcp_server._tool_health({"remediate": False})
            assert entered.is_set()
            assert "reconciliation exception evidence" in response["outcome_reasons"][0], response
            assert response["outcome_reasons"][1] == "health operation deadline exceeded"
    finally:
        release.set()


def test_health_read_exception_survives_deadline_during_formatting():
    from spendguard import mcp_server
    from spendguard.analyze.measurement import health_read_only

    release = threading.Event()
    entered = threading.Event()

    class BlockingHealthReadError(OSError):
        def __str__(self):
            entered.set()
            release.wait(PROBE_TIMEOUT_SECONDS)
            return "read exception evidence"

    result = {"lanes": {"lane": {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}, "partial": False}
    try:
        with patch.object(reliability, "sweep", return_value=result), \
             patch.object(reliability, "HEALTH_OVERALL_DEADLINE_S", DEADLINE_SECONDS), \
             patch.object(mcp_server, "HEALTH_MCP_RESPONSE_RESERVE_S", 0), \
             patch.object(health_read_only, "_route_health_reds_impl", side_effect=BlockingHealthReadError("read exception evidence")):
            response = mcp_server._tool_health({"remediate": False})
            assert entered.is_set()
            assert "read exception evidence" in response["outcome_reasons"][0], response
            assert response["outcome_reasons"][1] == "health operation deadline exceeded"
    finally:
        release.set()


if __name__ == "__main__":
    test_reliability_reasons_keep_observation_order_and_deduplicate()
    test_sweep_records_completed_metered_failure_before_lane_deadline()
    test_metered_exception_survives_deadline_during_traceback_formatting()
    test_metered_error_survives_deadline_during_failure_classification()
    test_estimate_price_failure_is_preserved_in_sweep_reasons()
    test_target_selection_fallback_failures_are_preserved()
    test_text_cli_reports_remediation_failure_from_shared_collector()
    test_remediation_exception_is_visible_while_logging_blocks()
    test_mcp_sweep_exception_is_visible_while_logging_blocks()
    test_health_write_exception_keeps_underlying_cause()
    test_reconciliation_exception_survives_deadline_during_formatting()
    test_health_read_exception_survives_deadline_during_formatting()
