"""A live lane probe must precede the readiness summary it refreshes."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-probe-summary-")

import contextlib
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from spendguard import config
from spendguard.generate.execution import execution_accessors
from spendguard.platform import lanes

SUMMARY_FIXTURE_LANE = "fixture"
SUMMARY_FIXTURE_LATENCY = 0
SUMMARY_FIXTURE_CLI = "fixture-cli"
SUMMARY_FIXTURE_KEYCHAIN = "fixture-keychain"


class LaneProbeSummaryFreshnessTests(unittest.TestCase):
    def test_lane_probe_summary_uses_fresh_result(self):
        state = {"probed": False}

        def freshness_fixture_probe():
            state["probed"] = True
            return [{"lane": SUMMARY_FIXTURE_LANE, "ok": True, "latency": SUMMARY_FIXTURE_LATENCY,
                     "causes": [{"kind": "ok"}]}]

        def freshness_fixture_summary():
            return ["ready" if state["probed"] else "login unverified"]

        output = io.StringIO()
        with (patch.object(lanes, "probe", side_effect=freshness_fixture_probe),
              patch.object(lanes, "lane_summary_lines", side_effect=freshness_fixture_summary),
              contextlib.redirect_stdout(output)):
            lanes.main(["--probe"])
        self.assertIn("ready", output.getvalue())
        self.assertNotIn("login unverified", output.getvalue())
        self.assertIn("OK", output.getvalue())

    def test_lane_probe_summary_reads_recorded_success(self):
        spec = {"lane": SUMMARY_FIXTURE_LANE, "provider": "fixture-provider", "kind": "cli",
                "creds": (), "keychain": SUMMARY_FIXTURE_KEYCHAIN, "login": "fixture-login"}
        module = SimpleNamespace(run_prompt=lambda *args, **kwargs: {"text": "ready", "error": None})
        output = io.StringIO()
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(config, "HOME", Path(directory)),
              patch.object(lanes.lane_registry, "all_lanes", return_value=[SUMMARY_FIXTURE_LANE]),
              patch.object(lanes.lane_registry, "lane_spec", return_value=spec),
              patch.object(execution_accessors, "resolve__executor", return_value=SUMMARY_FIXTURE_LANE),
              patch.object(lanes, "_lane_cli_presence", return_value=(True, SUMMARY_FIXTURE_CLI)),
              patch.object(lanes, "_lane_mods", return_value={SUMMARY_FIXTURE_LANE: module}),
              patch.object(lanes, "lane_metered_fallback_summary_line", return_value=None),
              patch.object(lanes, "_print_lane_reprobe_results"),
              patch.object(lanes.sys, "platform", "darwin"),
              patch.object(lanes.subprocess, "run", return_value=SimpleNamespace(returncode=0)),
              contextlib.redirect_stdout(output)):
            self.assertEqual(lanes.lanes_status()["lanes"][0]["auth"], "unknown")
            lanes.main(["--probe"])
            self.assertEqual(lanes.lanes_status()["lanes"][0]["auth"], "ok")
        self.assertIn("OK", output.getvalue())
        self.assertIn("ready", output.getvalue())
        self.assertNotIn("login unverified", output.getvalue())


def test_empty_probe_is_not_live():
    module = SimpleNamespace(run_prompt=lambda *args, **kwargs: {"text": "", "error": None})
    row = lanes._run_lane_probe(SUMMARY_FIXTURE_LANE, module, None)
    assert not row["ok"]
    assert row["error"]


if __name__ == "__main__":
    test_empty_probe_is_not_live()
    unittest.main()
