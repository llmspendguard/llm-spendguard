"""Resource-specific refusal guards for descriptor exhaustion."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-resource-emfile-attribution-")
import errno
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard.manage.token_operations import codex_daemon_broker, dispatch
from spendguard.store.configuration import ledger_connection

ATTRIBUTION_WORKERS = 1
ATTRIBUTION_DEADLINE_S = 1
ATTRIBUTION_KEY = "resource-attribution"
ATTRIBUTION_MEMORY_DATABASE = ":memory:"


def verify_ledger_descriptor_attribution():
    with patch.object(ledger_connection.sqlite3, "connect", side_effect=OSError(errno.EMFILE, "limit")):
        try:
            ledger_connection.open_ledger_connection(ATTRIBUTION_MEMORY_DATABASE)
        except ledger_connection.LedgerConnectionLimitError as error:
            assert "ledger" in str(error).lower()
            assert isinstance(error.__cause__, OSError) and error.__cause__.errno == errno.EMFILE
        else:
            raise AssertionError("ledger descriptor exhaustion was not refused")


def verify_slot_descriptor_attribution():
    with patch.object(dispatch.os, "open", side_effect=OSError(errno.EMFILE, "limit")):
        try:
            dispatch._acquire_xp(ATTRIBUTION_KEY, ATTRIBUTION_WORKERS, ATTRIBUTION_DEADLINE_S)
        except dispatch.DispatchTimeout as error:
            assert "slot" in str(error).lower()
            assert isinstance(error.__cause__, OSError) and error.__cause__.errno == errno.EMFILE
        else:
            raise AssertionError("slot descriptor exhaustion was not refused")


def verify_broker_socket_descriptor_attribution():
    with patch.object(codex_daemon_broker.socket, "socket", side_effect=OSError(errno.EMFILE, "limit")):
        result = codex_daemon_broker._CodexDaemonBroker(
            Mock(CALL_TIMEOUT_S=ATTRIBUTION_DEADLINE_S))._call_owner({})
    assert "socket" in result["error"].lower(), result


def verify_broker_descriptor_exhaustion_precedes_expired_admission():
    clock = [0.0]

    def exhaust_broker_descriptors(*args, **kwargs):
        clock[0] = ATTRIBUTION_DEADLINE_S
        raise OSError(errno.EMFILE, "limit")

    with patch.object(codex_daemon_broker, "time", private_module_time(
            codex_daemon_broker, monotonic=lambda: clock[0])), \
            patch.object(codex_daemon_broker.socket, "socket", side_effect=exhaust_broker_descriptors):
        result = codex_daemon_broker._CodexDaemonBroker(
            Mock(CALL_TIMEOUT_S=ATTRIBUTION_DEADLINE_S))._call_owner(
                {"admission_deadline": ATTRIBUTION_DEADLINE_S})
    assert "socket" in result["error"].lower(), result


if __name__ == "__main__":
    verify_ledger_descriptor_attribution()
    verify_slot_descriptor_attribution()
    verify_broker_socket_descriptor_attribution()
    verify_broker_descriptor_exhaustion_precedes_expired_admission()
    print("[OK] ledger, slot, socket EMFILE attribution")
