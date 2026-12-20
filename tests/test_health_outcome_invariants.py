"""The public health outcome fields agree for every combination of cause kinds."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-health-invariants-")

import contextlib
import io
import itertools
import json
import time
import unittest
from unittest.mock import patch

from spendguard import reliability
from spendguard.interface import cli, mcp_server


class HealthOutcomeInvariantTests(unittest.TestCase):
    def test_cause_combinations_agree_across_surfaces(self):
        self.assertTrue(hasattr(reliability, "derive_health_outcome"))
        kinds = ("ok", "warning", "failure", "unreviewed")
        for count in range(len(kinds) + 1):
            for combination in itertools.product(kinds, repeat=count):
                with self.subTest(combination=combination):
                    causes = [{"kind": kind, "source": str(index), "reason": kind}
                              for index, kind in enumerate(combination)]
                    expected = reliability.derive_health_outcome(causes)
                    if "failure" in combination:
                        wanted = ("failed", "unreviewed" in combination, True, "FAILED")
                    elif "unreviewed" in combination or not combination:
                        wanted = ("UNREVIEWED", True, True, "UNREVIEWED")
                    elif "warning" in combination:
                        wanted = ("warn", False, False, "WARN")
                    else:
                        wanted = ("ok", False, False, "OK")
                    self.assertEqual((expected["status"], expected["partial"],
                                      bool(expected["exit_code"]), expected["label"]), wanted)
                    result = {"causes": causes, "lanes": {}, "metered": {}, "actions": []}
                    reliability.sweep_outcome(result)
                    for key, value in expected.items():
                        self.assertEqual(result[key], value)
                    with patch.object(reliability, "sweep", return_value=dict(result)), \
                         patch.object(mcp_server, "_cached_health_reconciliation_lines", return_value=({}, {})):
                        mcp_result = mcp_server._health_operation_until_deadline(
                            {"run": False}, time.monotonic() + 1, {})
                    for key, value in expected.items():
                        self.assertEqual(mcp_result[key], value)
                    with patch.object(mcp_server, "_tool_health", return_value=result):
                        output = io.StringIO()
                        with contextlib.redirect_stdout(output):
                            exit_code = cli.cli_health_command(["--json"])
                        rendered = json.loads(output.getvalue())
                        self.assertEqual(exit_code, expected["exit_code"])
                        for key, value in expected.items():
                            self.assertEqual(rendered[key], value)
                        output = io.StringIO()
                        with contextlib.redirect_stdout(output):
                            exit_code = cli.cli_health_command([])
                        self.assertEqual(exit_code, expected["exit_code"])
                        self.assertIn(expected["label"], output.getvalue().splitlines())


if __name__ == "__main__":
    suite = unittest.TestSuite([HealthOutcomeInvariantTests("test_cause_combinations_agree_across_surfaces")])
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
