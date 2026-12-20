"""Estimate-only CLI results must use the same cause-derived outcome."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reliability-estimate-outcome-")

import contextlib
import io
import json
import unittest
from unittest.mock import patch

from spendguard import reliability


class ReliabilityEstimateCauseExitTests(unittest.TestCase):
    def test_json_estimate_returns_derived_exit_code(self):
        causes = [{"kind": "unreviewed", "source": "estimate", "reason": "estimate unavailable"}]
        result = {"lanes": {}, "metered": {}, "causes": causes}
        with patch.object(reliability, "sweep", return_value=result), \
             patch.object(reliability, "registered_cli_option_token", side_effect=lambda key: key.rsplit("/", 1)[-1]):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = reliability.main(["--json"])
        rendered = json.loads(output.getvalue())
        self.assertEqual(code, rendered["exit_code"])
        self.assertEqual(rendered["label"], "UNREVIEWED")
        self.assertTrue(rendered["partial"])

    def test_estimate_sweep_exposes_outcome(self):
        with patch.object(reliability, "plan", return_value={}), \
             patch.object(reliability, "sweep_estimate", return_value={}):
            result = reliability.sweep(run=False)
        self.assertEqual(result["label"], "UNREVIEWED")
        self.assertNotEqual(result["exit_code"], 0)
        self.assertTrue(result["partial"])

    def test_missing_probe_target_is_a_typed_unreviewed_observation(self):
        provider = "missing-target-provider"
        plan = {"lanes": [], "metered": [(provider, None)]}
        with patch.object(reliability, "plan", return_value=plan), \
             patch.object(reliability, "sweep_estimate", return_value={}):
            result = reliability.sweep(run=True)
        self.assertEqual(result["label"], "UNREVIEWED")
        self.assertTrue(any(cause["kind"] == "unreviewed" for cause in result["metered"][provider]["causes"]))

    def test_probe_reason_cannot_reclassify_a_failure(self):
        row = {"reachable": False, "reason": reliability._HEALTH_NO_PROBE_TARGET}
        cause = reliability._health_probe_cause("metered", "provider", row)
        self.assertEqual(cause["kind"], "failure")


if __name__ == "__main__":
    cases = ("test_json_estimate_returns_derived_exit_code", "test_estimate_sweep_exposes_outcome",
             "test_missing_probe_target_is_a_typed_unreviewed_observation", "test_probe_reason_cannot_reclassify_a_failure")
    suite = unittest.TestSuite(ReliabilityEstimateCauseExitTests(case) for case in cases)
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
