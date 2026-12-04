"""Real SQLite opens must supply connection-bound MCP descriptor evidence."""
import os
import tempfile
import threading
import sys

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="descriptor-ownership-")
    os.execv(sys.executable, [sys.executable, *sys.argv])
from pathlib import Path

os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp())
from unittest.mock import patch

from spendguard import config, mcp_fd_lifecycle
from spendguard.store.configuration import ledger_descriptor_ownership as ownership
from spendguard.store.configuration import ledger_connection as connection_source

OWNERSHIP_PROBE_TABLE = "descriptor_provenance"
OWNERSHIP_EVENT_TIMEOUT_S = 5


def verify_real_ledger_descriptor_provenance():
    with tempfile.TemporaryDirectory() as directory:
        ledger = Path(directory) / Path(config.db_path()).name
        connection = config.open_ledger_connection(ledger)
        try:
            connection.execute(f"CREATE TABLE {OWNERSHIP_PROBE_TABLE} (value)").close()
            connection.commit()
            owned = mcp_fd_lifecycle.report_mcp_owned_ledger_descriptors(ledger)
            observed = ownership.snapshot_ledger_family_descriptors(ledger)
            assert owned and set(owned) == observed, (owned, observed)
            from resource import RLIMIT_NOFILE, getrlimit
            soft, _ = getrlimit(RLIMIT_NOFILE)
            assert mcp_fd_lifecycle.attest_mcp_process_descriptors(
                os.getpid(), ledger, soft, owned)["fd_ok"] is True
            with ledger.open("rb") as extra:
                assert extra.fileno() not in owned
                assert mcp_fd_lifecycle.attest_mcp_process_descriptors(
                    os.getpid(), ledger, soft, owned)["fd_ok"] is False
            assert mcp_fd_lifecycle.attest_mcp_process_descriptors(
                os.getpid(), ledger, soft, None)["fd_ok"] is None
            with patch.object(ownership, "list_bound_ledger_descriptors", return_value=None):
                assert mcp_fd_lifecycle.report_mcp_owned_ledger_descriptors(ledger) is None
            sibling = config.open_ledger_connection(ledger)
            try:
                connection.close()
                assert set(ownership.list_bound_ledger_descriptors(ledger)) == ownership.snapshot_ledger_family_descriptors(ledger)
            finally:
                sibling.close()
        finally:
            connection.close()
        assert ownership.list_bound_ledger_descriptors(ledger) == []
    print("[OK] real connection ownership matches, extra fd fails, missing report unreviewed, close releases")




def verify_descriptor_close_serializes_with_open_capture():
    original_release = connection_source.release_bound_ledger_descriptors

    def require_capture_lock_on_descriptor_release(connection):
        assert ownership._ledger_descriptor_capture_lock._is_owned(), "native close must share the open capture lock"
        original_release(connection)

    with tempfile.TemporaryDirectory() as directory:
        ledger = Path(directory) / Path(config.db_path()).name
        with patch.object(connection_source, "release_bound_ledger_descriptors", require_capture_lock_on_descriptor_release):
            explicit = config.open_ledger_connection(ledger)
            explicit.close()
            finalized = config.open_ledger_connection(ledger)
            finalized.__del__()
    print("[OK] explicit close and destructor cannot race descriptor capture")


def verify_finalizer_does_not_wait_for_capture():
    with tempfile.TemporaryDirectory() as directory:
        ledger = Path(directory) / Path(config.db_path()).name
        connection = config.open_ledger_connection(ledger)
        finished = threading.Event()

        def finalize_under_admission():
            with connection_source._LEDGER_ADMISSION.lock:
                connection.__del__()
                finished.set()

        with ownership.serialize_ledger_descriptor_setup(None):
            worker = threading.Thread(target=finalize_under_admission, daemon=True)
            worker.start()
            assert finished.wait(OWNERSHIP_EVENT_TIMEOUT_S), "finalizer blocked on capture"
        worker.join()
    print("[OK] finalizer defers capture without holding admission")


def verify_maintenance_ownership_and_ceiling():
    with tempfile.TemporaryDirectory() as directory:
        ledger = Path(directory) / Path(config.db_path()).name
        pooled = config.open_ledger_connection(ledger)
        maintenance = config.open_ledger_maintenance_connection(ledger)
        try:
            observed = ownership.snapshot_ledger_family_descriptors(ledger)
            assert set(mcp_fd_lifecycle.report_mcp_owned_ledger_descriptors(ledger)) == observed
            with patch.object(connection_source, "ledger_connection_limit", return_value=1):
                assert mcp_fd_lifecycle.report_mcp_owned_ledger_descriptors(ledger) is None
        finally:
            maintenance.close()
            pooled.close()
    print("[OK] maintenance handles are bound and excess owners fail closed")


if __name__ == "__main__":
    verify_real_ledger_descriptor_provenance()
    verify_descriptor_close_serializes_with_open_capture()
    verify_finalizer_does_not_wait_for_capture()
    verify_maintenance_ownership_and_ceiling()
