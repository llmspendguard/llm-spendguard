"""Offline owner-lock and independent startup-budget regression."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-broker-attach-budget-")
from contextlib import contextmanager
from unittest.mock import Mock, patch
from spendguard import codex_daemon_broker
from spendguard.manage.token_operations import codex_broker_owner

ATTACH_TEST_TIME = 100.0
ATTACH_TEST_START_BUDGET = 11.0

@contextmanager
def attach_test_owner_lock(available):
    yield available


def test_broker_held_lock_reports_attach_timeout_without_starting():
    broker = codex_daemon_broker._CodexDaemonBroker(Mock())
    with patch.object(broker, "_become_owner_if_available", return_value=False), \
         patch.object(broker, "_call_owner", return_value=None), \
         patch.object(codex_daemon_broker.config, "single_instance_lock", side_effect=lambda _: attach_test_owner_lock(False)), \
         patch.object(codex_broker_owner, "ensure_codex_broker_owner_running") as start:
        result = broker.broker_run_warm("fixture")
    assert "attach timed out" in result["error"]
    start.assert_not_called()


def test_broker_absent_owner_has_independent_start_budget():
    broker = codex_daemon_broker._CodexDaemonBroker(Mock())
    with patch.object(broker, "_become_owner_if_available", return_value=False), \
         patch.object(broker, "_call_owner", side_effect=[None, {"text": "served"}]), \
         patch.object(codex_daemon_broker.config, "single_instance_lock", side_effect=lambda _: attach_test_owner_lock(True)), \
         patch.object(codex_daemon_broker.time, "monotonic", return_value=ATTACH_TEST_TIME), \
         patch.object(codex_daemon_broker, "_OWNER_START_TIMEOUT_S", ATTACH_TEST_START_BUDGET, create=True), \
         patch.object(codex_broker_owner, "ensure_codex_broker_owner_running") as start:
        assert broker.broker_run_warm("fixture")["text"] == "served"
    assert start.call_args.kwargs["deadline"] == ATTACH_TEST_TIME + ATTACH_TEST_START_BUDGET

if __name__ == "__main__":
    test_broker_held_lock_reports_attach_timeout_without_starting()
    test_broker_absent_owner_has_independent_start_budget()
