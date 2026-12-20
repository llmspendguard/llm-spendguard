"""Regressions for health observations that must affect the final outcome."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-health-cause-regressions-")

import unittest
from unittest.mock import patch

from spendguard import reliability
from spendguard.platform import lanes
from spendguard.generate.execution import vendor_call
from spendguard.manage.admission import LaneUnavailableRefusal


class HealthCauseRegressionTests(unittest.TestCase):
    def test_lane_status_views_succeed_without_probe_verdict(self):
        import contextlib
        import io
        for arguments in ([], ["--usage"]):
            output = io.StringIO()
            with self.subTest(arguments=arguments), patch.object(lanes, "lane_summary_lines", return_value=[]), \
                 patch.object(lanes, "lane_headroom", return_value=[]), \
                 patch("spendguard.analyze.treasury.lane_quota_cost.measured_lane_token_cost", return_value={}), \
                 patch.object(lanes, "probe", side_effect=AssertionError("unexpected probe")), \
                 contextlib.redirect_stdout(output):
                self.assertEqual(lanes.main(arguments), 0)
                self.assertNotIn("UNREVIEWED", output.getvalue())

    def test_timeout_does_not_replace_measured_health(self):
        resource = "cause-regression-timeout"
        reliability._persist_health({"lanes": {resource: {"reachable": True}}, "metered": {}})
        db = reliability._health_db()
        before = db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (resource,)).fetchone()
        result = {"lanes": {resource: {"reachable": False, "timed_out": True, "reason": "probe timed out"}},
                  "metered": {}, "partial": False}
        reliability._persist_health(result)
        self.assertEqual(db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (resource,)).fetchone(), before)

    def test_timeout_outcome_is_unreviewed_and_partial(self):
        result = {"lanes": {"cause-regression-timeout": {"reachable": False, "timed_out": True,
                                                           "reason": "probe timed out"}},
                  "metered": {}, "partial": False}
        self.assertEqual(reliability.sweep_outcome(result), "UNREVIEWED")
        self.assertTrue(result["partial"])

    def test_auth_status_exception_is_visible_to_probe(self):
        lane = "cause-regression-auth"
        spec = {"provider": lane, "login": "login"}
        with patch.object(lanes.lane_registry, "lane_spec", return_value=spec), \
             patch.object(lanes, "_lane_cli_presence", return_value=(False, None)), \
             patch.object(lanes, "_lane_auth", side_effect=RuntimeError("auth observation failed")):
            row = lanes._collect_lane_status_row(lane, "pool")
        self.assertIn("RuntimeError: auth observation failed", row.get("error", ""))

    def test_unexpected_health_read_exception_is_caught(self):
        with patch("spendguard.analyze.measurement.health_read_only._route_health_reds_impl",
                   side_effect=RuntimeError("reconciliation failed")):
            _, _, error = reliability._read_health_alert_snapshot(1)
        self.assertIn("RuntimeError: reconciliation failed", error)

    def test_health_write_failure_sets_partial(self):
        result = {"lanes": {"cause-regression-healthy": {"reachable": True}}, "metered": {}, "partial": False}
        self.assertEqual(reliability.sweep_outcome(result, write_failed="write failed"), "UNREVIEWED")
        self.assertTrue(result["partial"])

    def test_legacy_empty_record_is_unreviewed(self):
        result = {"lanes": {}, "metered": {}}
        self.assertEqual(reliability.sweep_outcome(result), "UNREVIEWED")
        self.assertEqual(result["causes"], [{"kind": "unreviewed", "source": "sweep",
                                              "reason": "legacy record carries no causes"}])
        self.assertTrue(result["partial"])
        self.assertNotEqual(result["exit_code"], 0)

    def test_lane_refusal_message_includes_executor_error(self):
        error = "cause-regression executor evidence"
        with patch("spendguard.analyze.measurement.record_decision"):
            with self.assertRaises(LaneUnavailableRefusal) as raised:
                vendor_call._record_lane_metering_transition("cause-regression-lane", "miss:lane_error", lane_error=error)
        self.assertIn(error, str(raised.exception))


if __name__ == "__main__":
    cases = (
        "test_lane_status_views_succeed_without_probe_verdict",
        "test_timeout_does_not_replace_measured_health",
        "test_timeout_outcome_is_unreviewed_and_partial",
        "test_auth_status_exception_is_visible_to_probe",
        "test_unexpected_health_read_exception_is_caught",
        "test_health_write_failure_sets_partial",
        "test_legacy_empty_record_is_unreviewed",
        "test_lane_refusal_message_includes_executor_error",
    )
    suite = unittest.TestSuite(HealthCauseRegressionTests(case) for case in cases)
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
