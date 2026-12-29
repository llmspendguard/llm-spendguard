"""Offline checks that warm helper sizing does not cap plan calls."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-codex-pool-limit-reason-')
import os
from contextlib import redirect_stderr
from io import StringIO
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from spendguard import codex_daemon, dispatch
from spendguard.manage.token_operations import codex_daemon_broker
from spendguard.store.configuration import config_store

POOL_LIMIT_CASES = (
    (2, 11, 12, "advisor.codex_daemon_pool_size", 2),
    (11, 3, 12, "advisor.codex_daemon_pool_size", 11),
    (11, 12, 4, "advisor.codex_daemon_pool_size", 11),
)


class CodexPoolLimitReasonGuard(unittest.TestCase):
    def test_pool_size_binding_reason_and_status(self):
        for size, global_cap, lane_cap, reason, expected in POOL_LIMIT_CASES:
            settings = {"advisor": {"codex_daemon_pool_size": size}, "dispatch": {
                "global_concurrency": global_cap, "lane_concurrency_codex": lane_cap}}
            with self.subTest(reason=reason), patch.dict(os.environ, {}, clear=True), \
                    patch.object(config_store, "_cfg", return_value=settings):
                self.assertEqual(dispatch.codex_concurrency_with_reason(), (expected, reason, expected))
                pool = codex_daemon._CodexDaemonPool(SimpleNamespace)
                status = pool.pool_lifecycle_status()
                self.assertEqual(status["configured_size"], size)
                self.assertEqual(status["effective_size"], expected)
                self.assertEqual(status["binding_limit"], {"setting": reason, "value": expected})

    def test_pool_owner_logs_binding_reason_at_startup(self):
        size, global_cap, lane_cap, reason, expected = POOL_LIMIT_CASES[-1]
        settings = {"advisor": {"codex_daemon_pool_size": size}, "dispatch": {
            "global_concurrency": global_cap, "lane_concurrency_codex": lane_cap}}
        with patch.dict(os.environ, {}, clear=True), patch.object(config_store, "_cfg", return_value=settings):
            pool = codex_daemon._CodexDaemonPool(SimpleNamespace)
            broker = codex_daemon_broker._CodexDaemonBroker(pool)
            output = StringIO()
            with patch.object(broker, "_become_owner_if_available", return_value=True), \
                    patch.object(broker._stopping, "wait", return_value=True), redirect_stderr(output):
                self.assertTrue(broker.broker_owner_serve_forever())
            self.assertEqual(output.getvalue().strip(),
                             f"[spendguard] codex warm helpers configured {size}, effective {expected}: "
                             f"from {reason}={expected}")

    def test_pool_owner_serves_when_capacity_logging_fails(self):
        pool = codex_daemon._CodexDaemonPool(SimpleNamespace)
        broker = codex_daemon_broker._CodexDaemonBroker(pool)
        with patch.object(broker, "_become_owner_if_available", return_value=True), \
                patch.object(broker._stopping, "wait", return_value=True), \
                patch.object(pool, "pool_log_capacity_limit", side_effect=OSError("fixture failure")), \
                patch.object(codex_daemon_broker.config, "warn_once") as warning:
            self.assertTrue(broker.broker_owner_serve_forever())
        self.assertIn("capacity", warning.call_args.args[0])
        self.assertIn("fixture failure", warning.call_args.args[0])

    def test_generic_lane_fallback_names_its_binding_setting(self):
        size, _, lane_cap, _, _ = POOL_LIMIT_CASES[-1]
        settings = {"advisor": {"codex_daemon_pool_size": size}, "dispatch": {"lane_concurrency": lane_cap}}
        with patch.dict(os.environ, {}, clear=True), patch.object(config_store, "_cfg", return_value=settings):
            self.assertEqual(dispatch.codex_concurrency_with_reason(),
                             (size, "advisor.codex_daemon_pool_size", size))

class CodexPoolSizingChangeGuard(unittest.TestCase):
    def test_changed_limits_report_restart(self):
        settings = {"advisor": {"codex_daemon_pool_size": 8}, "dispatch": {
            "global_concurrency": 7, "lane_concurrency_codex": 6}}
        with patch.dict(os.environ, {}, clear=True), patch.object(config_store, "_cfg", return_value=settings):
            pool = codex_daemon._CodexDaemonPool(SimpleNamespace)
            settings["dispatch"]["global_concurrency"] = 5
            status = pool.pool_lifecycle_status()
            self.assertEqual(status["started_sizing"]["effective_size"], 8)
            self.assertEqual(status["current_sizing"]["effective_size"], 8)
            self.assertFalse(status["restart_required"])
            settings["advisor"]["codex_daemon_pool_size"] = 5
            status = pool.pool_lifecycle_status()
            self.assertEqual(status["current_sizing"]["effective_size"], 5)
            self.assertTrue(status["restart_required"])
            self.assertIn("restart", status["restart_notice"].lower())

    def test_binding_ties_include_environment_source(self):
        settings = {"advisor": {"codex_daemon_pool_size": 8}, "dispatch": {
            "global_concurrency": 2, "lane_concurrency_codex": 8}}
        with patch.dict(os.environ, {"SPENDGUARD_DISPATCH_LANE_CONCURRENCY_CODEX": "2"}, clear=True), \
                patch.object(config_store, "_cfg", return_value=settings):
            _, reason, _ = dispatch.codex_concurrency_with_reason()
            self.assertEqual(reason, "advisor.codex_daemon_pool_size")

    def test_all_tied_limits_are_named(self):
        settings = {"advisor": {"codex_daemon_pool_size": 8}, "dispatch": {
            "global_concurrency": 2, "lane_concurrency_codex": 2}}
        with patch.dict(os.environ, {}, clear=True), patch.object(config_store, "_cfg", return_value=settings):
            _, reason, _ = dispatch.codex_concurrency_with_reason()
            self.assertEqual(reason, "advisor.codex_daemon_pool_size")

    def test_environment_source_is_named_when_alone_binding(self):
        settings = {"advisor": {"codex_daemon_pool_size": 8}, "dispatch": {
            "global_concurrency": 8, "lane_concurrency_codex": 8}}
        with patch.dict(os.environ, {"SPENDGUARD_DISPATCH_LANE_CONCURRENCY_CODEX": "2"}, clear=True), \
                patch.object(config_store, "_cfg", return_value=settings):
            _, reason, _ = dispatch.codex_concurrency_with_reason()
            self.assertEqual(reason, "advisor.codex_daemon_pool_size")

    def test_repeated_owner_start_logs_each_time(self):
        settings = {"advisor": {"codex_daemon_pool_size": 2}, "dispatch": {
            "global_concurrency": 8, "lane_concurrency_codex": 8}}
        output = StringIO()
        with patch.dict(os.environ, {}, clear=True), patch.object(config_store, "_cfg", return_value=settings), \
                redirect_stderr(output):
            pool = codex_daemon._CodexDaemonPool(SimpleNamespace)
            pool.pool_log_capacity_limit()
            pool.pool_log_capacity_limit()
        self.assertEqual(len(output.getvalue().splitlines()), 2)

    def test_pool_size_binding_is_logged(self):
        settings = {"advisor": {"codex_daemon_pool_size": 2}, "dispatch": {
            "global_concurrency": 8, "lane_concurrency_codex": 8}}
        with patch.dict(os.environ, {}, clear=True), patch.object(config_store, "_cfg", return_value=settings):
            pool = codex_daemon._CodexDaemonPool(SimpleNamespace)
            output = StringIO()
            with redirect_stderr(output):
                pool.pool_log_capacity_limit()
            self.assertIn("advisor.codex_daemon_pool_size", output.getvalue())


if __name__ == "__main__":
    unittest.main()
