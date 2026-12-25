"""Offline lifecycle and lane isolation regressions; every process/runner is fixtured."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-root-exit-and-lane-probe-isolation-")
import logging
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil
from spendguard import codex_exec, gate, lane_registry, lanes, reliability
from spendguard.manage import token_operations
from spendguard.manage.token_operations import process_group_reaper

ISOLATION_FAILURE_REASON = "offline runner unavailable"
ISOLATION_STOP_REASON = "offline deliberate stop"
ISOLATION_TEST_TIMEOUT = codex_exec.CODEX_MCP_EXIT_WAIT_S
# Bounds a failing run only: a passing run continues as soon as the last probe worker enters.
PROBE_ENTRY_WATCHDOG_S = 60


class RootExitAndLaneProbeIsolationTests(unittest.TestCase):
    def exercise_root_capture_fixture(self, root):
        child = MagicMock()
        child.__enter__.return_value = child
        child.pid = root.pid
        child.returncode = 0
        child.communicate.return_value = ("", "")
        child.poll.return_value = child.returncode
        with patch.object(codex_exec, "_codex_stdio_reap_policy", return_value=([], set())), \
                patch.object(process_group_reaper, "spawn_recorded_lane_process", return_value=child), \
                patch.object(psutil, "Process", return_value=root), \
                patch.object(codex_exec, "_reap_captured_codex_stdio"), \
                patch.object(codex_exec.threading, "Thread") as tracker, \
                patch.object(logging.getLogger(codex_exec.__name__), "handle") as logs:
            tracker.side_effect = lambda **kw: SimpleNamespace(start=lambda: kw["target"](*kw["args"]), join=lambda: None)
            result = codex_exec._run_cold_codex_with_reaper(
                [sys.executable], timeout=ISOLATION_TEST_TIMEOUT, env={}, cwd=None)
        self.assertEqual(result.returncode, child.returncode)
        return [call.args[0] for call in logs.call_args_list]

    def test_codex_capture_exited_root_has_no_warning_traceback(self):
        for failure_type in (psutil.NoSuchProcess, psutil.AccessDenied):
            with self.subTest(failure_type=failure_type):
                root = MagicMock(pid=os.getpid())
                root.is_running.return_value = False
                root.children.side_effect = failure_type(root.pid)
                records = self.exercise_root_capture_fixture(root)
                self.assertFalse([record for record in records if record.levelno >= logging.WARNING or record.exc_info])

    def test_codex_capture_live_child_inspection_error_has_traceback(self):
        for failure_type in (RuntimeError, psutil.AccessDenied):
            with self.subTest(failure_type=failure_type):
                root = MagicMock(pid=os.getpid())
                descendant = MagicMock(pid=root.pid)
                descendant.is_running.return_value = True
                descendant.create_time.side_effect = failure_type(ISOLATION_FAILURE_REASON)
                root.children.side_effect = [[descendant], psutil.NoSuchProcess(root.pid)]
                records = self.exercise_root_capture_fixture(root)
                self.assertTrue([record for record in records if record.levelno >= logging.ERROR and record.exc_info])

    def exercise_lane_isolation_fixture(self, failure):
        failing_lane, healthy_lane, *_ = lane_registry.all_lanes()
        failing_runner = MagicMock(side_effect=failure)
        healthy_runner = MagicMock(return_value={"text": "ok"})
        modules = {failing_lane: SimpleNamespace(run_prompt=failing_runner, run_cold_prompt=failing_runner),
                   healthy_lane: SimpleNamespace(run_prompt=healthy_runner, run_cold_prompt=healthy_runner)}
        status = {"lanes": [{"lane": name, "enabled": True} for name in modules]}
        with patch.object(lanes, "_lane_mods", return_value=modules), \
                patch.object(lanes, "lanes_status", return_value=status), \
                patch.object(lanes, "_record_probe"), \
                patch.object(reliability, "plan", return_value={"lanes": list(modules), "metered": []}):
            if isinstance(failure, gate.deliberate_stop_types()):
                with self.assertRaises(type(failure)):
                    lanes.probe()
                result = reliability.sweep(run=True)
                self.assertEqual(result["outcome"], "UNREVIEWED")
                self.assertIn(str(failure), result["partial_reason"])
                return
            rows = {row["lane"]: row for row in lanes.probe()}
            self.assertFalse(rows[failing_lane]["ok"])
            self.assertIn(str(failure), rows[failing_lane]["error"])
            self.assertTrue(rows[healthy_lane]["ok"])
            matrix = reliability.sweep(run=True)["lanes"]
            self.assertFalse(matrix[failing_lane]["reachable"])
            self.assertIn(str(failure), matrix[failing_lane]["reason"])
            self.assertTrue(matrix[healthy_lane]["reachable"])

    def test_probe_and_sweep_preserve_named_lane_failure_isolation(self):
        for failure_type in (FileNotFoundError, RuntimeError):
            with self.subTest(failure_type=failure_type):
                self.exercise_lane_isolation_fixture(failure_type(ISOLATION_FAILURE_REASON))

    def test_probe_and_sweep_propagate_deliberate_lane_stop(self):
        failure_type = gate.deliberate_stop_types()[0]
        self.exercise_lane_isolation_fixture(failure_type(ISOLATION_STOP_REASON))

    def test_lane_probes_start_before_either_finishes(self):
        """No probe finishes until every probe has started, however late a worker thread starts."""
        from threading import Event, Lock
        order = []
        lock = Lock()
        all_started = Event()
        def simultaneous(*args, **kwargs):
            with lock:
                order.append("started")
                if order.count("started") == len(modules):
                    all_started.set()
            overlapped = all_started.wait(PROBE_ENTRY_WATCHDOG_S)
            with lock:
                order.append("finished")
            return {"text": "ok"} if overlapped else {"error": "lane probes did not overlap"}
        modules = {name: SimpleNamespace(run_prompt=simultaneous, run_cold_prompt=simultaneous)
                   for name in lane_registry.all_lanes()[:2]}
        status = {"lanes": [{"lane": name, "enabled": True} for name in modules]}
        with patch.object(lanes, "_lane_mods", return_value=modules), \
                patch.object(lanes, "lanes_status", return_value=status), \
                patch.object(lanes, "_lane_probe_scheduling_facts", return_value={"workers": len(modules)}), \
                patch.object(lanes, "_record_probe"):
            rows = lanes.probe()
        self.assertEqual(order, ["started"] * len(modules) + ["finished"] * len(modules))
        self.assertEqual(len(rows), len(modules))
        self.assertTrue(all(row["ok"] for row in rows))

    def test_lane_probes_follow_metered_completion(self):
        from spendguard.platform import platform_accessors
        events = []
        def lane_probe(**kwargs):
            events.append("lane")
            return []
        def metered_probe(provider, model, timeout_s):
            events.append("metered")
            return provider, {"model": model, "reachable": True, "latency_s": 0.1, "timed_out": False}
        plan = {"lanes": [("lane", None)], "metered": [("provider", "model")]}
        with patch.object(reliability, "plan", return_value=plan), \
                patch.object(reliability, "sweep_estimate", return_value={}), \
                patch.object(platform_accessors, "resolve_probe", side_effect=lane_probe), \
                patch.object(reliability, "_probe_metered_one", side_effect=metered_probe):
            result = reliability.sweep(run=True)
        self.assertTrue(result["metered"]["provider"]["reachable"])
        self.assertEqual(events, ["metered", "lane"])

    def test_lane_probes_overlap_and_deadline_returns_timeout(self):
        """Every probe is inside its lane at once, and the deadline returns a timed-out row for each.

        The order is fixed by events, not by elapsed time: the clock `lanes` reads stands still until every
        worker has entered, and only then does the wait the probe asked for run out.
        """
        import concurrent.futures
        import time
        from threading import Event, Lock
        entered, finished, requested_waits, probe_futures = [], [], [], []
        lock = Lock()
        all_entered, release = Event(), Event()
        clock = SimpleNamespace(now=0.0)
        window = ISOLATION_TEST_TIMEOUT / 10
        real_wait = concurrent.futures.wait

        def blocked(*args, **kwargs):
            with lock:
                entered.append(True)
                if len(entered) == len(modules):
                    all_entered.set()
            release.wait(2 * PROBE_ENTRY_WATCHDOG_S)
            finished.append(True)
            return {"text": "ok"}

        def expire_wait_after_every_entry(futures, timeout=None, **kwargs):
            probe_futures.extend(futures)
            requested_waits.append(timeout)
            self.assertIsNotNone(timeout, "the probe must bound its wait by the deadline")
            self.assertTrue(all_entered.wait(PROBE_ENTRY_WATCHDOG_S), "lane probes did not overlap")
            clock.now += timeout
            return real_wait(futures, timeout=0, **kwargs)

        modules = {name: SimpleNamespace(run_prompt=blocked, run_cold_prompt=blocked)
                   for name in lane_registry.all_lanes()[:2]}
        status = {"lanes": [{"lane": name, "enabled": True} for name in modules]}
        # Lane admission keeps its own wall clock, so it is replaced here; it is not what this case is about.
        with patch.object(lanes, "_lane_mods", return_value=modules), \
                patch.object(lanes, "lanes_status", return_value=status), \
                patch.object(lanes, "_lane_probe_scheduling_facts", return_value={"workers": len(modules)}), \
                patch.object(lanes, "_record_probe"), \
                patch.object(lanes, "time", MagicMock(wraps=time, monotonic=lambda: clock.now)), \
                patch.object(token_operations, "resolve_acquire_explicit_lane"), \
                patch.object(token_operations, "resolve_release_explicit_lane"), \
                patch.object(concurrent.futures, "wait", expire_wait_after_every_entry):
            try:
                rows = lanes.probe(deadline=window)
                self.assertEqual(finished, [], "the probe must return while its workers are still blocked")
                self.assertEqual(len(entered), len(modules))
                self.assertEqual(requested_waits, [window])
                self.assertEqual({row["lane"] for row in rows}, set(modules))
                self.assertEqual(len(rows), len(modules))
                self.assertTrue(all(row["timed_out"] and row["latency_s"] > 0 for row in rows))
            finally:
                # The workers leave while the replacements are still in place.
                release.set()
                real_wait([future for future in probe_futures if not future.cancelled()])

    def test_codex_probe_uses_standard_runner(self):
        import time
        cold = MagicMock(side_effect=AssertionError("cold runner must not bypass the standard runner"))
        standard = MagicMock(return_value={"text": "ok"})
        module = SimpleNamespace(run_prompt=standard, run_cold_prompt=cold)
        status = {"lanes": [{"lane": "codex", "enabled": True}]}
        # The clock stands still and admission is replaced, so a slow start cannot use up the probe's budget.
        with patch.object(lanes, "_lane_mods", return_value={"codex": module}), \
                patch.object(lanes, "lanes_status", return_value=status), \
                patch.object(lanes, "time", MagicMock(wraps=time, monotonic=lambda: 0.0)), \
                patch.object(token_operations, "resolve_acquire_explicit_lane"), \
                patch.object(token_operations, "resolve_release_explicit_lane"), \
                patch.object(lanes, "_record_probe"):
            rows = lanes.probe(timeout_s=ISOLATION_TEST_TIMEOUT)
        self.assertTrue(rows[0]["ok"])
        standard.assert_called_once()
        cold.assert_not_called()


if __name__ == "__main__":
    unittest.main()
