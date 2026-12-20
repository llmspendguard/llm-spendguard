"""Probe producers expose observations before sweep aggregation."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-health-probe-causes-")

import unittest
import concurrent.futures
import queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

from spendguard.analyze.measurement import reliability
from spendguard.platform import lanes


class HealthProbeProducerCauseTests(unittest.TestCase):
    def test_lane_configuration_warning_is_a_cause(self):
        module = SimpleNamespace(run_prompt=Mock(return_value={"text": "ok"}))
        with patch.object(lanes.config, "_cfg_get", return_value="invalid"):
            row = lanes._scheduled_lane_probe("example", module, 1, None)
        self.assertTrue(any(cause["kind"] == "warning" for cause in row["causes"]))

    def test_completed_clipped_metered_deadline_is_a_cause(self):
        clock = [0.0]
        deadline = 1.0
        def fake_sdk_call(*args, **kwargs):
            clock[0] = deadline
            return {"error": "probe timed out", "timed_out": True, "failure_kind": "timeout"}

        real_wait = concurrent.futures.wait
        real_get = queue.Queue.get
        with patch.object(reliability, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
             patch.object(reliability, "plan", return_value={"lanes": [], "metered": [("example", "model")]}), \
             patch.object(reliability, "sweep_estimate", return_value={}), \
             patch.object(reliability._execution_accessors, "resolve_call", side_effect=fake_sdk_call), \
             patch("importlib.import_module"), \
             patch("spendguard.platform.platform_accessors.resolve_register_consumer"), \
             patch.object(queue.Queue, "get", lambda self, *args, **kwargs: real_get(self)), \
             patch("concurrent.futures.wait", side_effect=lambda futures, timeout: real_wait(futures)):
            result = reliability.sweep(run=True, timeout_s=2, deadline=deadline)
        self.assertTrue(any(cause["reason"] == "overall deadline exceeded" for cause in result["causes"]))

    def test_lane_producer_classifies_probe_results(self):
        for reply, kind in (({"text": "ok"}, "ok"), ({"error": "failure"}, "failure"),
                            ({"timed_out": True}, "unreviewed")):
            with self.subTest(kind=kind):
                result = lanes._run_lane_probe("example", SimpleNamespace(run_prompt=Mock(return_value=reply)), 1)
                self.assertEqual(result["causes"][0]["kind"], kind)

    def test_metered_producer_classifies_probe_results(self):
        for reply, kind in (({"served_by_metered_api": True}, "ok"),
                            ({"error": "failure", "failure_kind": "auth"}, "failure"),
                            ({"error": "timeout", "timed_out": True, "failure_kind": "timeout"}, "unreviewed")):
            with self.subTest(kind=kind), patch.object(reliability._execution_accessors, "resolve_call", return_value=reply):
                _, result = reliability._probe_metered_one("example", "model", 1)
                self.assertEqual(result["causes"][0]["kind"], kind)


if __name__ == "__main__":
    cases = ("test_lane_producer_classifies_probe_results", "test_metered_producer_classifies_probe_results",
             "test_lane_configuration_warning_is_a_cause", "test_completed_clipped_metered_deadline_is_a_cause")
    suite = unittest.TestSuite(HealthProbeProducerCauseTests(case) for case in cases)
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
