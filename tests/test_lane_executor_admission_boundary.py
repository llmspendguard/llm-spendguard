"""A lane must admit after preparing its request, before starting the provider."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-executor-admission-")

import unittest
import tempfile
import secrets
import threading
from types import SimpleNamespace
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from spendguard.generate.execution import (antigravity_exec, codex_exec, execution_accessors, grok_exec, kimi_exec,
                                            subscription_exec, zai_exec, zcode_exec)
from spendguard.manage.admission.spend_refusal_error import SpendGateRefused
from spendguard.manage.token_operations.kimi_daemon import _KimiAcpDaemon

from spendguard.manage.token_operations import process_group_reaper
from _runner_budget_calibration import scaled_test_hang_guard_seconds

CODEX_EXECUTION_TIMEOUT_S = 5


class LaneExecutorAdmissionBoundary(unittest.TestCase):
    def test_cold_codex_paths_refuse_before_provider(self):
        from spendguard import execution_journal

        token = execution_accessors.bulk_fan_admission_context.set((None, lambda: False))
        try:
            with (tempfile.TemporaryDirectory() as scratch,
                  patch.object(codex_exec, "_bin", return_value="executable"),
                  patch("spendguard.config.lane_exec_env", return_value={}),
                  patch.object(execution_journal, "current_durable_execution_id", return_value="execution"),
                  patch.object(execution_journal, "durable_execution_payload_paths",
                               return_value={name: Path(scratch) / name for name in ("result", "stdout", "stderr")}),
                  patch.object(codex_exec, "_mcp_disable_flags", return_value=[]),
                  patch.object(codex_exec, "_plugin_disable_flags", return_value=[]),
                  patch.object(codex_exec, "_codex_delegate_read_only_tool_approval_arguments", return_value=[]),
                  patch.object(codex_exec, "_validate_codex_exec_approval_boundary"),
                  patch.object(codex_exec, "_codex_stdio_reap_policy"),
                  patch("subprocess.Popen", side_effect=AssertionError("provider started")) as provider):
                for executor in (codex_exec.run_cold_prompt, codex_exec._run_agentic_codex_exec_inner):
                    provider.reset_mock()
                    with self.subTest(executor=executor.__name__):
                        with self.assertRaises(SpendGateRefused):
                            executor("prompt", cwd=tempfile.gettempdir())
                        provider.assert_not_called()
        finally:
            execution_accessors.bulk_fan_admission_context.reset(token)

    def test_stalled_codex_preparation_expires_before_spawn(self):
        from spendguard import execution_journal

        entered = threading.Event()
        release = threading.Event()
        expired = threading.Event()
        failures = []

        def prepare(*_args, **_kwargs):
            entered.set()
            if not release.wait(scaled_test_hang_guard_seconds()):
                raise TimeoutError("test preparation did not resume")
            return None

        def execute():
            token = execution_accessors.bulk_fan_admission_context.set((None, lambda: not expired.is_set()))
            try:
                codex_exec._run_cold_codex_with_reaper(["executable"], CODEX_EXECUTION_TIMEOUT_S, {},
                                                      tempfile.gettempdir())
            except BaseException as error:
                failures.append(error)
            finally:
                execution_accessors.bulk_fan_admission_context.reset(token)

        with (patch.object(execution_journal, "current_durable_execution_id", return_value=None),
              patch.object(codex_exec, "_codex_stdio_reap_policy", side_effect=prepare),
              patch("subprocess.Popen", side_effect=AssertionError("provider started")) as provider):
            worker = threading.Thread(target=execute)
            worker.start()
            try:
                self.assertTrue(entered.wait(scaled_test_hang_guard_seconds()))
                expired.set()
            finally:
                release.set()
                worker.join(scaled_test_hang_guard_seconds())
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], SpendGateRefused)
            provider.assert_not_called()

    def test_stalled_process_preparation_refuses_before_spawn(self):
        prepared = []
        def prepare_process_identity():
            prepared.append(True)
            return 0
        def refuse_spawn(provider, *args, **kwargs):
            self.assertEqual(prepared, [True])
            raise SpendGateRefused("admission expired during process preparation")
        process = SimpleNamespace(create_time=prepare_process_identity)
        with (patch.object(process_group_reaper.psutil, "Process", return_value=process),
              patch.object(process_group_reaper.subprocess, "Popen") as provider,
              patch.object(process_group_reaper, "record_owned_lane_group")):
            with self.assertRaises(SpendGateRefused):
                process_group_reaper.spawn_recorded_lane_process(
                    ["executable"], lane="fixture", admit_spawn=refuse_spawn)
            provider.assert_not_called()

    def test_warm_kimi_refuses_after_session_preparation(self):
        daemon = _KimiAcpDaemon()
        prepared = []
        def admit():
            self.assertEqual(prepared, [True])
            return False
        token = execution_accessors.bulk_fan_admission_context.set((None, admit))
        try:
            with (tempfile.TemporaryFile() as pipe,
                  patch.object(daemon, "_enter_warm_evidence_scope", return_value=None),
                  patch.object(daemon, "_leave_warm_evidence_scope"),
                  patch.object(daemon, "_cancel_idle_shutdown"),
                  patch.object(daemon, "_schedule_idle_shutdown"),
                  patch.object(daemon, "ensure_running", return_value=SimpleNamespace(stdin=pipe)),
                  patch.object(daemon, "_send_request", return_value=({"_rid": 1},
                               {"result": {"sessionId": "session"}})) as prepare,
                  patch("os.set_blocking"),
                  patch("select.select", side_effect=lambda *_: (prepared.append(True) or ([], [pipe.fileno()], []))),
                  patch("os.write") as provider):
                with self.assertRaises(SpendGateRefused):
                    daemon.run_warm("prompt", admit_prompt=execution_accessors.admit_prepared_provider_call)
                prepare.assert_called_once()
                provider.assert_not_called()
        finally:
            execution_accessors.bulk_fan_admission_context.reset(token)

    def test_all_cold_lane_executors_refuse_before_provider(self):
        for module in (antigravity_exec, grok_exec, kimi_exec, subscription_exec, zcode_exec, zai_exec):
            with self.subTest(executor=module.__name__), ExitStack() as stack:
                token = execution_accessors.bulk_fan_admission_context.set((None, lambda: False))
                stack.callback(execution_accessors.bulk_fan_admission_context.reset, token)
                if module is zai_exec:
                    stack.enter_context(patch.object(module, "_key", return_value=secrets.token_urlsafe()))
                    stack.enter_context(patch.object(module, "_base_url", return_value=Path(tempfile.gettempdir()).as_uri()))
                    provider = stack.enter_context(patch.object(module, "_open_zai_url"))
                    kwargs = {"max_tokens": 1}
                else:
                    stack.enter_context(patch.object(module, "_bin", return_value="executable"))
                    stack.enter_context(patch("spendguard.config.lane_exec_env", return_value={}))
                    provider = stack.enter_context(patch.object(process_group_reaper.subprocess, "Popen"))
                    kwargs = {} if module is subscription_exec else {"agentic": True, "cwd": tempfile.gettempdir()}
                with self.assertRaises(SpendGateRefused):
                    module.run_prompt("prompt", **kwargs)
                provider.assert_not_called()

    def test_expired_admission_refuses_after_preparation(self):
        prepared = []
        def prepare_environment(_executable):
            prepared.append(True)
            return {}
        def admit():
            self.assertEqual(prepared, [True])
            return False
        token = execution_accessors.bulk_fan_admission_context.set((None, admit))
        try:
            with (patch.object(zcode_exec, "_bin", return_value="executable"),
                  patch("spendguard.config.lane_exec_env", side_effect=prepare_environment),
                  patch.object(process_group_reaper.subprocess, "Popen") as provider):
                with self.assertRaises(SpendGateRefused):
                    zcode_exec.run_prompt("prompt")
                provider.assert_not_called()
        finally:
            execution_accessors.bulk_fan_admission_context.reset(token)


if __name__ == "__main__":
    unittest.main()
