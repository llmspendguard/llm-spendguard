"""Clock-shape regressions for delegate lifecycle maintenance."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-delegate-lifecycle-now-updated-timestamp-")
from contextlib import contextmanager
import datetime
from pathlib import Path
import socket
import sqlite3
from unittest.mock import patch

import pytest

from spendguard.manage.token_operations import delegate_jobs
from spendguard.store.spend_search.ledger_read import LedgerTimeBoundError


DELEGATE_CLOCK_JOB = "bound-shape-delegate-clock-job"
DELEGATE_CLOCK_ROW = "2026-01-01T00:30:00+00:00"
DELEGATE_CLOCK_UTC = datetime.datetime.fromisoformat("2026-01-01T01:00:00+00:00")
DELEGATE_CLOCK_OFFSET = datetime.timezone(datetime.timedelta(hours=2))
DELEGATE_CLOCK_HOUR = int(datetime.timedelta(hours=1).total_seconds())
DELEGATE_CLOCK_EXECUTION_ID = "bound-shape-delegate-clock-execution"


@contextmanager
def delegate_clock_database(stale_grace, orphan_grace):
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE delegate_jobs (job_id TEXT, state TEXT, updated_ts TEXT, owning_host TEXT, execution_id TEXT)")
    connection.execute("INSERT INTO delegate_jobs VALUES (?, ?, ?, ?, ?)",
                       (DELEGATE_CLOCK_JOB, delegate_jobs.DELEGATE_JOB_RUNNING_STATE,
                        DELEGATE_CLOCK_ROW, socket.gethostname(), None))

    @contextmanager
    def delegate_clock_connection(*_args, **_kwargs):
        yield connection

    settings = {"stale_running_grace_s": stale_grace, "orphan_running_grace_s": orphan_grace,
                "batch_size": 10}
    try:
        with patch.object(delegate_jobs, "_open_delegate_jobs_connection", delegate_clock_connection), \
             patch.object(delegate_jobs, "_delegate_jobs_maintenance_settings", return_value=settings):
            yield
    finally:
        connection.close()


def test_delegate_lifecycle_now_stale_updated_timestamp_offset():
    """maintain_delegate_job_lifecycle normalizes the updated_ts stale cutoff."""
    with delegate_clock_database(DELEGATE_CLOCK_HOUR, DELEGATE_CLOCK_HOUR):
        canonical = delegate_jobs.maintain_delegate_job_lifecycle(now=DELEGATE_CLOCK_UTC, retain_payloads=False)
        offset = delegate_jobs.maintain_delegate_job_lifecycle(
            now=DELEGATE_CLOCK_UTC.astimezone(DELEGATE_CLOCK_OFFSET), retain_payloads=False)
    assert canonical["reap_eligible_total"] == 0
    assert offset["reap_eligible_total"] == canonical["reap_eligible_total"]


def test_delegate_lifecycle_now_orphan_updated_timestamp_offset():
    """maintain_delegate_job_lifecycle normalizes the updated_ts orphan cutoff."""
    with delegate_clock_database(0, DELEGATE_CLOCK_HOUR):
        canonical = delegate_jobs.maintain_delegate_job_lifecycle(now=DELEGATE_CLOCK_UTC, retain_payloads=False)
        offset = delegate_jobs.maintain_delegate_job_lifecycle(
            now=DELEGATE_CLOCK_UTC.astimezone(DELEGATE_CLOCK_OFFSET).replace(microsecond=1), retain_payloads=False)
    assert canonical["skipped"] == [DELEGATE_CLOCK_JOB]
    assert offset["reclaimed"] == canonical["reclaimed"]
    assert offset["skipped"] == canonical["skipped"]


def test_delegate_lifecycle_now_canonical_updated_timestamp():
    with delegate_clock_database(0, DELEGATE_CLOCK_HOUR):
        report = delegate_jobs.maintain_delegate_job_lifecycle(now=DELEGATE_CLOCK_UTC, retain_payloads=False)
    assert report["reap_eligible_total"] == 1
    assert report["skipped"] == [DELEGATE_CLOCK_JOB]
    assert report["reclaimed"] == []


def test_delegate_lifecycle_fractional_cutoffs_include_boundary_second():
    boundary = datetime.datetime.fromisoformat(DELEGATE_CLOCK_ROW)
    with delegate_clock_database(0, 0):
        exact = delegate_jobs.maintain_delegate_job_lifecycle(now=boundary, retain_payloads=False)
        fractional = delegate_jobs.maintain_delegate_job_lifecycle(
            now=boundary.replace(microsecond=1), retain_payloads=False)
    assert exact["reap_eligible_total"] == 0
    assert fractional["reap_eligible_total"] == 1
    assert fractional["reclaimed"] == [DELEGATE_CLOCK_JOB]
    assert fractional["skipped"] == []


def test_delegate_lifecycle_fractional_archive_cutoff_includes_boundary_second():
    boundary = datetime.datetime.fromisoformat(DELEGATE_CLOCK_ROW)
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE delegate_jobs (job_id TEXT, state TEXT, updated_ts TEXT, result_payload TEXT, payload_archive_path TEXT)")
    connection.execute("INSERT INTO delegate_jobs VALUES (?, ?, ?, ?, ?)",
                       (DELEGATE_CLOCK_JOB, next(iter(delegate_jobs.DELEGATE_JOB_TERMINAL_STATES)),
                        DELEGATE_CLOCK_ROW, "payload", None))

    @contextmanager
    def fractional_archive_connection(*_args, **_kwargs):
        yield connection

    settings = {"payload_retention_days": 0, "batch_size": 10}
    try:
        with patch.object(delegate_jobs, "_open_delegate_jobs_connection", fractional_archive_connection), \
             patch.object(delegate_jobs, "_delegate_jobs_maintenance_settings", return_value=settings), \
             patch.object(delegate_jobs, "_delegate_payload_archive_directory", return_value=Path(".")):
            exact = delegate_jobs.maintain_delegate_job_lifecycle(now=boundary, reap_running=False)
            fractional = delegate_jobs.maintain_delegate_job_lifecycle(
                now=boundary.replace(microsecond=1), reap_running=False)
        assert exact["archive_eligible_total"] == 0
        assert fractional["archive_eligible_total"] == 1
    finally:
        connection.close()


def test_delegate_lifecycle_reclaimed_updated_timestamp_is_utc_second():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE delegate_jobs (job_id TEXT, state TEXT, updated_ts TEXT, owning_host TEXT, execution_id TEXT, terminal_reason TEXT)")
    connection.execute("INSERT INTO delegate_jobs VALUES (?, ?, ?, ?, ?, ?)",
                       (DELEGATE_CLOCK_JOB, delegate_jobs.DELEGATE_JOB_RUNNING_STATE,
                       DELEGATE_CLOCK_ROW, socket.gethostname(), DELEGATE_CLOCK_EXECUTION_ID, None))

    @contextmanager
    def reclaimed_timestamp_connection(*_args, **_kwargs):
        yield connection

    settings = {"stale_running_grace_s": 0, "orphan_running_grace_s": 0, "batch_size": 10}
    try:
        with patch.object(delegate_jobs, "_open_delegate_jobs_connection", reclaimed_timestamp_connection), \
             patch.object(delegate_jobs, "_delegate_jobs_maintenance_settings", return_value=settings), \
             patch("spendguard.manage.token_operations.execution_journal.recover_durable_execution", return_value={}), \
             patch.object(delegate_jobs, "_delegate_job_executor_proven_gone", return_value=True), \
             patch.object(delegate_jobs, "recover_delegate_job_execution"), \
             patch.object(delegate_jobs, "_delegate_job_row", return_value={"state": delegate_jobs.DELEGATE_JOB_RUNNING_STATE}), \
             patch.object(delegate_jobs, "_vacuum_delegate_job_free_pages", return_value="completed"):
            delegate_jobs.maintain_delegate_job_lifecycle(
                execute=True, retain_payloads=False,
                now=DELEGATE_CLOCK_UTC.astimezone(DELEGATE_CLOCK_OFFSET).replace(microsecond=1))
        assert connection.execute("SELECT updated_ts FROM delegate_jobs").fetchone()[0] == DELEGATE_CLOCK_UTC.isoformat(timespec="seconds")
    finally:
        connection.close()


@pytest.mark.parametrize("bad_clock", [DELEGATE_CLOCK_UTC.replace(tzinfo=None), "unparseable-delegate-clock", True, object()])
def test_delegate_lifecycle_now_invalid_updated_timestamp(bad_clock):
    """maintain_delegate_job_lifecycle rejects unsupported updated_ts clocks."""
    with delegate_clock_database(0, DELEGATE_CLOCK_HOUR):
        with pytest.raises(LedgerTimeBoundError):
            delegate_jobs.maintain_delegate_job_lifecycle(now=bad_clock, retain_payloads=False)


if __name__ == "__main__":
    import traceback

    failures = []
    for check in (test_delegate_lifecycle_now_stale_updated_timestamp_offset, test_delegate_lifecycle_now_orphan_updated_timestamp_offset,
                  test_delegate_lifecycle_now_canonical_updated_timestamp,
                  test_delegate_lifecycle_fractional_cutoffs_include_boundary_second,
                  test_delegate_lifecycle_fractional_archive_cutoff_includes_boundary_second,
                  test_delegate_lifecycle_reclaimed_updated_timestamp_is_utc_second):
        try:
            check()
        except Exception:
            failures.append(check.__name__)
            traceback.print_exc()
    for clock in (DELEGATE_CLOCK_UTC.replace(tzinfo=None), "unparseable-delegate-clock", True, object()):
        try:
            test_delegate_lifecycle_now_invalid_updated_timestamp(clock)
        except BaseException:
            failures.append(f"test_delegate_lifecycle_now_invalid_updated_timestamp({clock!r})")
            traceback.print_exc()
    if failures:
        raise AssertionError(f"delegate clock checks failed: {failures}")
