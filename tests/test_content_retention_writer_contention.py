"""Retention survives writer contention and reports background delivery gaps."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import json
import sqlite3
import sys
import threading
from unittest.mock import patch

from _pytest_fixture_bridge import run_pytest_style
from spendguard import config
from spendguard.store.call_corpus import content_retention
from spendguard.store import money_ledger
from spendguard.store.money_ledger import ledger_writer

RETENTION_TEST_WATCHDOG_SECONDS = 15
RETENTION_TEST_SYNC_PROGRESS_SECONDS = 3
RETENTION_TEST_QUEUE_CAPACITY = 1
RETENTION_TEST_SHUTDOWN_TIMEOUT_SECONDS = 0.1
RETENTION_TEST_CALL_ID = __name__
RETENTION_TEST_SATURATION_CALL_ID = __name__ + ":saturation"
RETENTION_TEST_PROMPT = {"text": "complete prompt"}
RETENTION_TEST_SYSTEM = {"text": "complete system"}
RETENTION_TEST_RESPONSE = {"text": "complete response"}


def test_slow_retention_preparation_does_not_block_unrelated_writer():
    preparing = threading.Event()
    release = threading.Event()
    completed = threading.Event()
    original_encode = content_retention._encode_complete_value

    def delay_retention_encoding(value):
        preparing.set()
        assert release.wait(RETENTION_TEST_WATCHDOG_SECONDS)
        return original_encode(value)

    def prepare_retention():
        content_retention.enqueue_governed_call_content(
            RETENTION_TEST_CALL_ID, RETENTION_TEST_PROMPT, RETENTION_TEST_SYSTEM, RETENTION_TEST_RESPONSE)

    def run_unrelated_writer():
        ledger_writer.run_ledger_write(lambda: None)
        completed.set()

    with (patch.object(content_retention, "content_retention_enabled", return_value=True),
          patch.object(content_retention, "_encode_complete_value", side_effect=delay_retention_encoding)):
        preparation_thread = threading.Thread(target=prepare_retention)
        writer_thread = threading.Thread(target=run_unrelated_writer)
        try:
            preparation_thread.start()
            assert preparing.wait(RETENTION_TEST_WATCHDOG_SECONDS)
            writer_thread.start()
            assert completed.wait(RETENTION_TEST_SYNC_PROGRESS_SECONDS), "preparation blocked the writer"
        finally:
            release.set()
            preparation_thread.join(RETENTION_TEST_WATCHDOG_SECONDS)
            if writer_thread.ident is not None:
                writer_thread.join(RETENTION_TEST_WATCHDOG_SECONDS)
            ledger_writer.close_ledger_writers()
        assert not preparation_thread.is_alive()
        assert not writer_thread.is_alive()


def test_retention_waits_for_sqlite_writer_without_blocking_caller():
    with patch.object(content_retention, "content_retention_enabled", return_value=True):
        connection = content_retention._content_retention_db()
        connection.close()
        ledger_writer.run_ledger_write(lambda: None)
        with ledger_writer.admit_live_ledger_writer(config.db_path()) as owner:
            background_jobs = owner.background_jobs
        locked = sqlite3.connect(config.db_path())
        attempted = threading.Event()
        sync_completed = threading.Event()
        sync_errors = []
        original_write = content_retention._write_prepared_retained_content

        def observe_retention_sqlite_write(prepared):
            attempted.set()
            return original_write(prepared)

        def invoke_synchronous_ledger_work():
            try:
                ledger_writer.run_ledger_write(lambda: None)
            except BaseException as error:
                sync_errors.append(error)
            finally:
                sync_completed.set()

        try:
            locked.execute("BEGIN IMMEDIATE")
            with patch.object(content_retention, "_write_prepared_retained_content", observe_retention_sqlite_write):
                content_retention.enqueue_governed_call_content(
                    RETENTION_TEST_CALL_ID, RETENTION_TEST_PROMPT, RETENTION_TEST_SYSTEM, RETENTION_TEST_RESPONSE)
                assert attempted.wait(RETENTION_TEST_WATCHDOG_SECONDS), "queued retention never reached the SQLite lock"
                assert content_retention.read_retained_call_content(locked, RETENTION_TEST_CALL_ID) is None
                synchronous_worker = threading.Thread(target=invoke_synchronous_ledger_work, daemon=True)
                synchronous_worker.start()
                synchronous_progress = sync_completed.wait(RETENTION_TEST_SYNC_PROGRESS_SECONDS)
                locked.rollback()
                synchronous_worker.join(RETENTION_TEST_WATCHDOG_SECONDS)
                assert synchronous_progress, "background retention blocked synchronous writer work"
                assert not sync_errors, sync_errors
                drained = threading.Event()
                drain_worker = threading.Thread(target=lambda: (background_jobs.join(), drained.set()), daemon=True)
                drain_worker.start()
                assert drained.wait(RETENTION_TEST_WATCHDOG_SECONDS), "retention did not finish after unlock"
            reader = sqlite3.connect(config.db_path())
            try:
                retained = content_retention.read_retained_call_content(reader, RETENTION_TEST_CALL_ID)
            finally:
                reader.close()
            assert tuple(json.loads(value) for value in retained) == (
                RETENTION_TEST_PROMPT, RETENTION_TEST_SYSTEM, RETENTION_TEST_RESPONSE)
        finally:
            locked.rollback()
            locked.close()


def test_retention_queue_saturation_reports_a_named_gap():
    ledger_writer.run_ledger_write(lambda: None)
    with (patch.object(content_retention, "content_retention_enabled", return_value=True),
          patch.object(content_retention._content_retention_logger, "error") as report_gap,
          ledger_writer.admit_live_ledger_writer(config.db_path()) as owner):
        original_capacity = owner.background_jobs.maxsize
        try:
            assert owner.background_jobs.empty()
            owner.background_jobs.maxsize = RETENTION_TEST_QUEUE_CAPACITY
            content_retention.enqueue_governed_call_content(
                RETENTION_TEST_SATURATION_CALL_ID, RETENTION_TEST_PROMPT, RETENTION_TEST_SYSTEM, RETENTION_TEST_RESPONSE)
            content_retention.enqueue_governed_call_content(
                RETENTION_TEST_SATURATION_CALL_ID, RETENTION_TEST_PROMPT, RETENTION_TEST_SYSTEM, RETENTION_TEST_RESPONSE)
            assert report_gap.call_count == 1
            assert report_gap.call_args.args[1:] == (RETENTION_TEST_SATURATION_CALL_ID, "Full")
        finally:
            owner.background_jobs.maxsize = original_capacity
    ledger_writer.close_ledger_writers()


def test_retention_background_failure_reports_a_named_gap():
    reported = threading.Event()
    reports = []

    def capture_retention_failure(*args, **kwargs):
        reports.append(args)
        reported.set()

    with (patch.object(content_retention, "content_retention_enabled", return_value=True),
          patch.object(content_retention, "_write_prepared_retained_content", side_effect=ValueError("write failed")),
          patch.object(content_retention._content_retention_logger, "error", side_effect=capture_retention_failure)):
        content_retention.enqueue_governed_call_content(
            RETENTION_TEST_CALL_ID, RETENTION_TEST_PROMPT, RETENTION_TEST_SYSTEM, RETENTION_TEST_RESPONSE)
        assert reported.wait(RETENTION_TEST_WATCHDOG_SECONDS), "background failure was not reported"
        assert reports[0][1:] == (RETENTION_TEST_CALL_ID, "ValueError")


def test_deferred_retention_worker_failure_reports_a_named_gap():
    ledger_writer.run_ledger_write(lambda: None)
    with ledger_writer.admit_live_ledger_writer(config.db_path()) as owner:
        original_get = owner.jobs.get
    attempted = threading.Event()
    reported = threading.Event()
    worker_failed = threading.Event()
    reports = []

    def defer_retention(*args, **kwargs):
        attempted.set()
        raise BlockingIOError("writer busy")

    def fail_worker_after_deferral(*args, **kwargs):
        if attempted.is_set() and not worker_failed.is_set():
            worker_failed.set()
            raise RuntimeError("worker queue failed")
        return original_get(*args, **kwargs)

    def capture_deferred_retention_gap(*args, **kwargs):
        reports.append(args)
        reported.set()

    with (patch.object(content_retention, "content_retention_enabled", return_value=True),
          patch.object(content_retention, "_write_prepared_retained_content", side_effect=defer_retention),
          patch.object(content_retention._content_retention_logger, "error", side_effect=capture_deferred_retention_gap),
          patch.object(owner.jobs, "get", side_effect=fail_worker_after_deferral)):
        content_retention.enqueue_governed_call_content(
            RETENTION_TEST_CALL_ID, RETENTION_TEST_PROMPT, RETENTION_TEST_SYSTEM, RETENTION_TEST_RESPONSE)
        assert attempted.wait(RETENTION_TEST_WATCHDOG_SECONDS), "retention was not deferred"
        owner.thread.join(RETENTION_TEST_WATCHDOG_SECONDS)
        assert not owner.thread.is_alive(), "injected worker failure did not stop the owner"
        assert reported.is_set(), "deferred retention failure was not reported"
        assert reports[0][1:] == (RETENTION_TEST_CALL_ID, "RuntimeError")
        assert owner.background_jobs.unfinished_tasks == 0


def test_retention_connection_limit_reports_a_named_gap():
    with (patch.object(content_retention, "content_retention_enabled", return_value=True),
          patch.object(money_ledger, "enqueue_ledger_write", side_effect=config.LedgerConnectionLimitError()),
          patch.object(content_retention._content_retention_logger, "error") as report_gap):
        content_retention.enqueue_governed_call_content(
            RETENTION_TEST_CALL_ID, RETENTION_TEST_PROMPT, RETENTION_TEST_SYSTEM, RETENTION_TEST_RESPONSE)
        assert report_gap.call_args.args[1:] == (RETENTION_TEST_CALL_ID, "LedgerConnectionLimitError")


def test_retention_missing_writer_connection_reports_named_gap():
    def execute_without_writer(callback, on_failure):
        try:
            callback()
        except Exception as error:
            on_failure(error)

    with (patch.object(content_retention, "content_retention_enabled", return_value=True),
          patch.object(money_ledger, "enqueue_ledger_write", side_effect=execute_without_writer),
          patch.object(money_ledger, "current_ledger_writer_connection", return_value=None),
          patch.object(content_retention, "_create_content_retention_schema") as create_schema,
          patch.object(content_retention._content_retention_logger, "error") as report_gap):
        content_retention.enqueue_governed_call_content(
            RETENTION_TEST_CALL_ID, RETENTION_TEST_PROMPT, RETENTION_TEST_SYSTEM, RETENTION_TEST_RESPONSE)
        create_schema.assert_not_called()
        assert report_gap.call_args.args[1:] == (RETENTION_TEST_CALL_ID, "RuntimeError")
        assert "writer connection unavailable" in str(report_gap.call_args.kwargs["exc_info"][1])


def test_retention_uses_writer_connection_after_home_changes():
    with (patch.object(money_ledger, "current_ledger_writer_connection") as current_connection,
          patch.object(content_retention.config, "db_path", side_effect=AssertionError("home changed")),
          patch.object(content_retention, "_create_content_retention_schema") as create_schema):
        content_retention._write_prepared_retained_content(())
        current_connection.assert_called_once_with()
        create_schema.assert_called_once_with(current_connection.return_value)


def test_retention_snapshots_mutable_content_before_returning():
    call_id = __name__ + ":snapshot"
    prompt = {"nested": ["original prompt"]}
    system = {"nested": ["original system"]}
    response = {"nested": ["original response"]}
    with (patch.object(content_retention, "content_retention_enabled", return_value=True),
          ledger_writer.admit_live_ledger_writer(config.db_path()) as owner):
        content_retention.enqueue_governed_call_content(call_id, prompt, system, response)
        prompt["nested"].append("changed")
        system["nested"].append("changed")
        response["nested"].append("changed")
        jobs = owner.background_jobs
    drained = threading.Event()
    threading.Thread(target=lambda: (jobs.join(), drained.set()), daemon=True).start()
    assert drained.wait(RETENTION_TEST_WATCHDOG_SECONDS), "snapshot retention did not finish"
    reader = sqlite3.connect(config.db_path())
    try:
        retained = content_retention.read_retained_call_content(reader, call_id)
    finally:
        reader.close()
    assert tuple(json.loads(value) for value in retained) == (
        {"nested": ["original prompt"]}, {"nested": ["original system"]}, {"nested": ["original response"]})


def test_retention_shutdown_timeout_reports_each_pending_call():
    call_ids = (__name__ + ":shutdown-first", __name__ + ":shutdown-second")
    ledger_writer.run_ledger_write(lambda: None)
    locked = sqlite3.connect(config.db_path())
    attempted = threading.Event()
    reports = []
    original_write = content_retention._write_prepared_retained_content

    def observe_shutdown_retention_attempt(prepared):
        attempted.set()
        return original_write(prepared)

    def capture_shutdown_retention_gap(*args, **kwargs):
        reports.append(args)

    try:
        locked.execute("BEGIN IMMEDIATE")
        with (patch.object(content_retention, "content_retention_enabled", return_value=True),
              patch.object(content_retention, "_write_prepared_retained_content", observe_shutdown_retention_attempt),
              patch.object(content_retention._content_retention_logger, "error", side_effect=capture_shutdown_retention_gap),
              patch.object(config, "ledger_read_pool_settings", return_value=(1, RETENTION_TEST_SHUTDOWN_TIMEOUT_SECONDS))):
            for call_id in call_ids:
                content_retention.enqueue_governed_call_content(call_id, RETENTION_TEST_PROMPT,
                                                                RETENTION_TEST_SYSTEM, RETENTION_TEST_RESPONSE)
            assert attempted.wait(RETENTION_TEST_WATCHDOG_SECONDS), "retention did not encounter the writer lock"
            ledger_writer.close_ledger_writers()
            assert {report[1] for report in reports} == set(call_ids)
            assert all(report[2] == "TimeoutError" for report in reports)
            locked.rollback()
            with ledger_writer._ledger_writer_registry_lock:
                owners = tuple(ledger_writer._ledger_writer_registry.values())
            for owner in owners:
                owner.thread.join(RETENTION_TEST_WATCHDOG_SECONDS)
                assert not owner.thread.is_alive()
            assert len(reports) == len(call_ids), "retention gap reported twice"
    finally:
        locked.rollback()
        locked.close()


if __name__ == "__main__":
    sys.exit(run_pytest_style(globals()))
