"""Regression guards for health sweep scheduling and deadline metadata."""
import time
import unittest
from unittest import mock

from spendguard.analyze.measurement import reliability
from spendguard.platform import lanes, platform_accessors
from spendguard.interface import mcp_server


class HealthSweepPhaseContract(unittest.TestCase):
    def test_metered_finishes_before_lanes_and_timeout_is_partial(self):
        events = []
        plan = {"lanes": [("example", None)], "metered": [("example", "model")]}
        def metered(*args):
            events.append("metered")
            return "example", {"reachable": True}
        def lane(**kwargs):
            events.append("lane")
            return [{"lane": "example", "ok": False, "timed_out": True}]
        with mock.patch.object(reliability, "plan", return_value=plan), \
             mock.patch.object(reliability, "sweep_estimate", return_value={}), \
             mock.patch.object(reliability, "_probe_metered_one", side_effect=metered), \
             mock.patch.object(platform_accessors, "resolve_register_consumer"), \
             mock.patch.object(platform_accessors, "resolve_probe", side_effect=lane):
            result = reliability.sweep(run=True)
        self.assertEqual(events, ["metered", "lane"])
        self.assertIn("warmup_s", result)
        self.assertTrue(result["partial"])
        self.assertEqual(reliability._remediation_failure_class(result["lanes"]["example"]), "timeout")

    def test_health_surface_preserves_sweep_metadata(self):
        scheduling = {"workers": 2, "cpu_count": 8, "load_average": 6, "configured_workers": None,
                      "minimum_workers": 1}
        sweep_result = {"lanes": {}, "metered": {}, "partial": True, "warmup_s": 0.25,
                        "lane_scheduling": scheduling, "partial_reason": "warm-up deadline exceeded"}
        with mock.patch.object(reliability, "sweep", return_value=sweep_result):
            result = mcp_server._health_operation_until_deadline({"run": False}, time.monotonic() + 1, {})
        self.assertEqual(result["warmup_s"], sweep_result["warmup_s"])
        self.assertEqual(result["lane_scheduling"], scheduling)
        self.assertEqual(result["partial_reason"], sweep_result["partial_reason"])

    def test_slow_warmup_is_bounded_and_named(self):
        plan = {"lanes": [], "metered": [("example", "model")]}
        budget = 0.05
        with mock.patch.object(reliability, "plan", return_value=plan), \
             mock.patch.object(reliability, "sweep_estimate", return_value={}), \
             mock.patch.object(platform_accessors, "resolve_register_consumer", side_effect=lambda: time.sleep(budget * 4)):
            started = time.monotonic()
            result = reliability.sweep(run=True, deadline=started + budget)
        self.assertLess(time.monotonic() - started, budget * 3)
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
             mock.patch.object(lanes, "_run_lane_probe", return_value={}) as runner:
            row = lanes._scheduled_lane_probe("gemini", object(), 20, time.monotonic() + 1)
        self.assertTrue(row["timeout_clipped"])
        self.assertLessEqual(runner.call_args.args[2], 1)


if __name__ == "__main__":
    unittest.main()
