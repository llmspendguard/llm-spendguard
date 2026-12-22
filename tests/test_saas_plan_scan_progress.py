"""The sync phase publishes progress from its local plan transcript scan."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-saas-scan-progress-")

from unittest.mock import patch
from spendguard.egress import saas


def test_saas_plan_scan_progress_recorded():
    records = []
    files_done, files_total, bytes_read = 2, 3, 1024

    def refresh_with_scan(progress=None):
        assert progress is not None
        progress(files_done, files_total, bytes_read)

    with (patch.object(saas, "refresh_saas_plan_usage_basis", refresh_with_scan),
          patch.object(saas, "record_saas_sync_phase_progress", side_effect=lambda record: records.append(dict(record)))):
        saas.measure_saas_reconciliation_phase({}, saas.SAAS_SYNC_PHASE.plan_usage_basis, refresh_with_scan)
    assert any((row.get("files_done"), row.get("files_total"), row.get("bytes_read")) ==
               (files_done, files_total, bytes_read) for row in records)
    assert records[-1]["finished_at"] is not None


if __name__ == "__main__":
    test_saas_plan_scan_progress_recorded()
