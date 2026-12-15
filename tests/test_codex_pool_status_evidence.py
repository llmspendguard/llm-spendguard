"""Pool status reports worker lease and retirement evidence."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-pool-status-evidence-")
import os
import tempfile
from unittest.mock import Mock, patch

os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="sg-pool-status-"))

from spendguard import config
from spendguard.manage.token_operations.codex_daemon import _CodexDaemonPool


def test_pool_status_reports_lease_and_retirement():
    worker = Mock()
    settings = {**config.codex_daemon_pool_settings(), "isolate_homes": False}
    with patch.object(config, "codex_daemon_pool_settings", return_value=settings):
        pool = _CodexDaemonPool(lambda: worker, size=1)
    pool._pool_record_lifecycle("spawn", "test spawn", worker)
    pool._pool_record_lifecycle("retire", "test retirement", worker)
    with pool._pool_lock:
        pool._idle_workers.remove(worker)
        pool._pool_leases[id(worker)] = {"pid": os.getpid(), "thread": 1, "started_at": 1}
        pool._pool_last_errors[id(worker)] = "test error"
    status = pool.pool_lifecycle_status()
    assert status["workers"][0]["state"] == "leased"
    assert status["workers"][0]["lease_holder"]["pid"] == os.getpid()
    assert status["workers"][0]["age_s"] >= 0
    assert status["workers"][0]["last_error"] == "test error"
    assert status["events"][-1]["reason"] == "test retirement"
    assert status["counts"]["retire"] == 1


if __name__ == "__main__":
    test_pool_status_reports_lease_and_retirement()
    print("PASS test_pool_status_reports_lease_and_retirement")
