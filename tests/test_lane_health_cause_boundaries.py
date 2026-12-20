"""Lane probe persistence and refusal reasons retain their distinct causes."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-lane-cause-boundaries-")

import unittest
from unittest.mock import patch

from spendguard.platform import lanes
from spendguard.generate.execution import vendor_call
from spendguard.generate.execution import lane_health
from spendguard.manage.admission import LaneUnavailableRefusal


class LaneHealthCauseBoundaryTests(unittest.TestCase):
    def test_probe_cache_write_failure_keeps_probe_result(self):
        lane = "lane-cause-boundary"
        probe = {"lane": lane, "ok": True, "error": None, "timed_out": False}
        with patch.object(lanes, "_lane_mods", return_value={lane: object()}), \
             patch.object(lanes, "_lane_probe_scheduling_facts", return_value={"workers": 1}), \
             patch.object(lanes, "lanes_status", return_value={"lanes": [{"lane": lane, "enabled": True}]}), \
             patch.object(lanes, "_scheduled_lane_probe", return_value=probe), \
             patch.object(lanes, "_record_probe", side_effect=OSError("cache write failed")):
            row = lanes._probe_lane_set(None, None, None, False)[0]
        self.assertTrue(row["ok"])
        self.assertTrue(any(cause["kind"] == "unreviewed" and cause["exception_type"] == "OSError"
                            and "cache write failed" in cause["reason"] for cause in row["causes"]))

    def test_refusal_names_remedy_for_executor_cause(self):
        evidence = "executor cause evidence"
        with patch("spendguard.analyze.measurement.record_decision"):
            with self.assertRaises(LaneUnavailableRefusal) as raised:
                vendor_call._record_lane_metering_transition("lane-cause-boundary", "miss:auth", lane_error=evidence)
        message = str(raised.exception)
        self.assertIn(evidence, message)
        self.assertIn("error fix:", message)

    def test_auth_boundary_exception_returns_cause(self):
        with patch("spendguard.platform.platform_accessors.resolve_lane_auth_status",
                   side_effect=RuntimeError("auth lookup failed")):
            status = lane_health._authoritative_lane_auth_status("lane-cause-boundary")
        self.assertEqual(status["causes"][0]["exception_type"], "RuntimeError")
        self.assertIn("auth lookup failed", status["causes"][0]["reason"])

    def test_refusal_preserves_auth_observation_causes(self):
        cause = {"kind": "unreviewed", "source": "lane_auth_status", "reason": "auth observation failed",
                 "exception_type": "RuntimeError", "exception_message": "auth observation failed"}
        with patch("spendguard.analyze.measurement.record_decision"):
            with self.assertRaises(LaneUnavailableRefusal) as raised:
                vendor_call._record_lane_metering_transition("lane-cause-boundary", "miss:lane_error", causes=[cause])
        self.assertIn(cause, raised.exception.causes)
        self.assertIn(cause["reason"], str(raised.exception))


if __name__ == "__main__":
    cases = ("test_probe_cache_write_failure_keeps_probe_result", "test_refusal_names_remedy_for_executor_cause",
             "test_auth_boundary_exception_returns_cause", "test_refusal_preserves_auth_observation_causes")
    suite = unittest.TestSuite(LaneHealthCauseBoundaryTests(case) for case in cases)
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
