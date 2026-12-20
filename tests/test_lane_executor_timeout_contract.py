"""Offline regression for subprocess timeout metadata across lane executors."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-executor-timeout-contract-")

import subprocess
import sys
import unittest
from unittest.mock import patch

from spendguard import config, execution_journal
from spendguard.generate.execution import (
    antigravity_exec, grok_exec, kimi_exec, subscription_exec, zcode_exec,
)

FIXTURE_EXECUTABLE = "offline-executable"
FIXTURE_PROMPT = "offline prompt"
FIXTURE_TIMEOUT = 1
FIXTURE_DIRECTORY = "."


class LaneExecutorTimeoutContractTests(unittest.TestCase):
    def test_executor_preserves_invalid_provider_bytes(self):
        self.assert_executor_error_bytes(b"provider-detail\xfftail")

    def test_executor_preserves_carriage_returns_and_invalid_bytes(self):
        for evidence in (b"A\rB", b"A\r\nB", b"A\r\n\xff"):
            with self.subTest(evidence=evidence):
                self.assert_executor_error_bytes(evidence)

    def assert_executor_error_bytes(self, evidence):
        command = [sys.executable, "-c", "import sys; sys.stderr.buffer.write(" + repr(evidence) + "); sys.exit(1)"]
        executors = (antigravity_exec, grok_exec, kimi_exec, subscription_exec, zcode_exec)
        for executor in executors:
            with self.subTest(executor=executor.__name__):
                options = {} if executor is subscription_exec else {"agentic": True, "cwd": FIXTURE_DIRECTORY}
                owned_runner = executor.run_owned_lane_subprocess
                def run_fixture(_command, *, _owned_runner=owned_runner, **kwargs):
                    return _owned_runner(command, **kwargs)
                with (patch.object(executor, "_bin", return_value=FIXTURE_EXECUTABLE),
                      patch.object(config, "lane_exec_env", return_value={}),
                      patch.object(execution_journal, "current_durable_execution_id", return_value=None),
                      patch.object(executor, "run_owned_lane_subprocess", side_effect=run_fixture)):
                    result = executor.run_prompt(FIXTURE_PROMPT, **options)
                self.assertEqual(result["error"].encode("utf-8", "surrogateescape"), evidence)

    def test_executor_subprocess_timeout_is_explicit(self):
        executors = (antigravity_exec, grok_exec, kimi_exec, subscription_exec, zcode_exec)
        for executor in executors:
            with self.subTest(executor=executor.__name__):
                options = {} if executor is subscription_exec else {"agentic": True, "cwd": FIXTURE_DIRECTORY}
                with (patch.object(executor, "_bin", return_value=FIXTURE_EXECUTABLE),
                      patch.object(config, "lane_exec_env", return_value={}),
                      patch.object(execution_journal, "current_durable_execution_id", return_value=None),
                      patch.object(executor, "run_owned_lane_subprocess", side_effect=subprocess.TimeoutExpired(
                          FIXTURE_EXECUTABLE, FIXTURE_TIMEOUT))):
                    result = executor.run_prompt(FIXTURE_PROMPT, timeout=FIXTURE_TIMEOUT, **options)
                self.assertTrue(result.get("timed_out"), result)


if __name__ == "__main__":
    unittest.main()
