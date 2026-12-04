"""Real SQLite opens must supply connection-bound MCP descriptor evidence."""
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard import config, mcp_fd_lifecycle
from spendguard.store.configuration import ledger_descriptor_ownership as ownership
from spendguard.store.configuration import ledger_connection as connection_source

OWNERSHIP_PROBE_TABLE = "descriptor_provenance"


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


if __name__ == "__main__":
    verify_real_ledger_descriptor_provenance()
    verify_descriptor_close_serializes_with_open_capture()
