"""Regression guards for health sweep scheduling and deadline metadata."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-health-sweep-phase-contract-")
import time
import queue
import threading
import unittest
from unittest import mock
from types import SimpleNamespace

from spendguard.analyze.measurement import reliability
from spendguard.platform import lanes, platform_accessors
from spendguard.interface import mcp_server

HEALTH_SWEEP_TEST_NOW = 1000.0
HEALTH_SWEEP_TEST_BUDGET = 0.05


class HealthSweepPhaseContract(unittest.TestCase):
    def test_metered_finishes_before_lanes_and_measured_timeout_is_unreviewed(self):
        events = []
        plan = {"lanes": [("example", None)], "metered": [("example", "model")]}
        def metered(*args):
            events.append("metered")
            return "example", {"reachable": True, "causes": [{"kind": "ok", "source": "metered", "reason": "probe succeeded"}]}
        def lane(**kwargs):
            events.append("lane")
            return [{"lane": "example", "ok": False, "timed_out": True,
                     "causes": [{"kind": "unreviewed", "source": "lane", "reason": "probe timed out"}]}]
        with mock.patch.object(reliability, "plan", return_value=plan), \
             mock.patch.object(reliability, "sweep_estimate", return_value={}), \
             mock.patch.object(reliability, "_probe_metered_one", side_effect=metered), \
             mock.patch.object(platform_accessors, "resolve_register_consumer"), \
             mock.patch.object(platform_accessors, "resolve_probe", side_effect=lane):
            result = reliability.sweep(run=True)
        self.assertEqual(events, ["metered", "lane"])
        self.assertIn("warmup_s", result)
        self.assertTrue(result["partial"])
        self.assertEqual(result["status"], "UNREVIEWED")
        self.assertEqual(reliability._remediation_failure_class(result["lanes"]["example"]), "timeout")

    def test_health_surface_preserves_sweep_metadata(self):
        scheduling = {"workers": 2, "cpu_count": 8, "load_average": 6, "configured_workers": None,
                      "minimum_workers": 1}
        sweep_result = {"lanes": {}, "metered": {}, "partial": True, "warmup_s": 0.25,
                        "lane_scheduling": scheduling, "partial_reason": "warm-up deadline exceeded",
                        "causes": [{"kind": "unreviewed", "source": "warmup", "reason": "warm-up deadline exceeded"}]}
        with mock.patch.object(reliability, "sweep", return_value=sweep_result):
            result = mcp_server._health_operation_until_deadline({"run": False}, time.monotonic() + 1, {})
        self.assertEqual(result["warmup_s"], sweep_result["warmup_s"])
        self.assertEqual(result["lane_scheduling"], scheduling)
        self.assertEqual(result["partial_reason"], sweep_result["partial_reason"])

    def test_health_surface_reports_failed_persistence(self):
        sweep_result = {"lanes": {}, "metered": {}, "partial": False}
        with mock.patch.object(reliability, "sweep", return_value=sweep_result), \
             mock.patch.object(reliability, "_persist_health", return_value=False), \
             mock.patch.object(mcp_server, "_cached_health_reconciliation_lines", return_value=({}, {})):
            result = mcp_server.capability_health_operation({"run": True})
        self.assertTrue(result["partial"])
        self.assertEqual(result["outcome"], "UNREVIEWED")
        self.assertIn("health write failed", result["health_write_error"])
        self.assertNotIn("result is also cached", result["note"])

    def test_mcp_sweep_outcomes_cover_empty_partial_failure_and_success(self):
        cases = [({}, False, "UNREVIEWED"),
                 ({"example": {"reachable": True}}, True, "UNREVIEWED"),
                 ({"example": {"reachable": False}}, False, "failed"),
                 ({"example": {"reachable": True}}, False, "ok")]
        for lane_rows, partial, outcome in cases:
            causes = ([{"kind": "unreviewed", "source": "sweep", "reason": "incomplete"}]
                      if partial else [])
            if outcome == "ok":
                causes.append({"kind": "ok", "source": "lane", "reason": "probe succeeded"})
            if outcome == "failed":
                causes.append({"kind": "failure", "source": "lane", "reason": "probe failed"})
            sweep_result = {"lanes": lane_rows, "metered": {}, "partial": partial, "causes": causes}
            with self.subTest(outcome=outcome), \
                 mock.patch.object(reliability, "sweep", return_value=sweep_result), \
                 mock.patch.object(mcp_server, "_cached_health_reconciliation_lines", return_value=({}, {})):
                result = mcp_server._health_operation_until_deadline({"run": False}, time.monotonic() + 1, {})
                self.assertEqual(result["outcome"], outcome)

    def test_mcp_setup_error_is_reported_without_overwriting_health(self):
        setup_error = "OSError: setup evidence"
        sweep_result = {"lanes": {}, "metered": {}, "partial": True,
                        "partial_reason": "setup failed", "setup_error": setup_error}
        for run in (False, True):
            with self.subTest(run=run), \
                 mock.patch.object(reliability, "sweep", return_value=sweep_result), \
                 mock.patch.object(reliability, "_persist_health") as persist, \
                 mock.patch.object(mcp_server, "_cached_health_reconciliation_lines", return_value=({}, {})):
                progress = {}
                result = mcp_server._health_operation_until_deadline({"run": run}, time.monotonic() + 1, progress)
                self.assertEqual(result["outcome"], "UNREVIEWED")
                self.assertEqual(result["setup_error"], setup_error)
                self.assertEqual(progress["setup_error"], setup_error)
                persist.assert_not_called()
                self.assertNotIn("result is also cached", result["note"])

    def test_mcp_sweep_exception_is_unreviewed(self):
        with mock.patch.object(reliability, "sweep", side_effect=RuntimeError("setup failed")):
            result = mcp_server._health_operation_until_deadline({"run": True}, time.monotonic() + 1, {})
        self.assertEqual(result["outcome"], "UNREVIEWED")

    def test_mcp_outer_exception_is_unreviewed(self):
        with mock.patch.object(mcp_server, "_health_operation_until_deadline", side_effect=RuntimeError("failure")):
            result = mcp_server.capability_health_operation({"run": True})
        self.assertEqual(result["outcome"], "UNREVIEWED")

    def test_mcp_reconciliation_exception_makes_healthy_result_partial(self):
        from spendguard import ledger_sync

        sweep_result = {"lanes": {"example": {"reachable": True}}, "metered": {}, "partial": False}
        with mock.patch.object(reliability, "sweep", return_value=sweep_result), \
             mock.patch.object(ledger_sync, "cached_batch_verdict", side_effect=OSError("reconciliation evidence")):
            result = mcp_server.capability_health_operation({"run": False})
        self.assertTrue(result["partial"])
        self.assertEqual(result["outcome"], "UNREVIEWED")
        self.assertTrue(any("OSError" in reason and "reconciliation evidence" in reason
                            for reason in result["outcome_reasons"]))

    def test_slow_warmup_is_bounded_and_named(self):
        plan = {"lanes": [], "metered": [("example", "model")]}
        deadline = HEALTH_SWEEP_TEST_NOW + HEALTH_SWEEP_TEST_BUDGET
        pending = mock.Mock()
        pending.get.side_effect = queue.Empty
        with mock.patch.object(reliability, "plan", return_value=plan), \
             mock.patch.object(reliability, "sweep_estimate", return_value={}), \
             mock.patch.object(reliability, "time", SimpleNamespace(monotonic=lambda: HEALTH_SWEEP_TEST_NOW)), \
             mock.patch.object(queue, "Queue", return_value=pending), \
             mock.patch.object(threading, "Thread") as worker:
            result = reliability.sweep(run=True, deadline=deadline)
        worker.return_value.start.assert_called_once_with()
        pending.get.assert_called_once_with(timeout=min(reliability.HEALTH_WARMUP_DEADLINE_S,
                                                         deadline - HEALTH_SWEEP_TEST_NOW))
        self.assertTrue(result["partial"])
        self.assertIn("warm-up", result["partial_reason"])

    def test_lane_scheduling_exposes_actual_derivation(self):
        with mock.patch.object(lanes.config, "_cfg_get", return_value=None), \
             mock.patch.object(lanes.os, "cpu_count", return_value=8), \
             mock.patch.object(lanes.os, "getloadavg", return_value=(2.5, 0, 0)):
            facts = lanes._lane_probe_scheduling_facts()
        self.assertEqual(facts["workers"], 5)
        self.assertEqual(facts["cpu_count"], 8)
        self.assertEqual(facts["load_average"], 2.5)
        self.assertIsNone(facts["configured_workers"])

    def test_lane_timeout_clipped_at_actual_start(self):
        with mock.patch.object(lanes.config, "_cfg_get", return_value={}), \
             mock.patch.object(lanes, "time", SimpleNamespace(monotonic=lambda: HEALTH_SWEEP_TEST_NOW)), \
             mock.patch.object(lanes, "_run_lane_probe", return_value={}) as runner:
            row = lanes._scheduled_lane_probe("gemini", object(), 20, HEALTH_SWEEP_TEST_NOW + HEALTH_SWEEP_TEST_BUDGET)
        self.assertTrue(row["timeout_clipped"])
        self.assertEqual(runner.call_args.args[2], (HEALTH_SWEEP_TEST_NOW + HEALTH_SWEEP_TEST_BUDGET) - HEALTH_SWEEP_TEST_NOW)


if __name__ == "__main__":
    unittest.main()
