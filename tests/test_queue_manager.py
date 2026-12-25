"""Offline contract tests for structural queue cleanup and bounded conditional processing."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-queue-manager-")
import contextlib
import datetime
import functools
import io
import json
import os
import plistlib
import sys
import tempfile
from unittest.mock import Mock

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-queue-manager-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from spendguard import cli, fleet, lane_queue

TEST_INTENT = "queue-manager-contract"
TEST_STALE_DAYS = 1.0
TEST_RETAIN_DAYS = 7.0
TEST_OLD_DAYS = 30.0
TEST_FUTURE_DAYS = 1.0
TEST_ARCHIVE_FILENAME = "archive.jsonl"
TEST_CORRUPT_ARCHIVE_LINE = "{not-json"
TEST_UNDECODABLE_LINE_COUNT = 1
TEST_ARCHIVE_SEGMENT_COUNTS = (1, 50)
TEST_ARCHIVE_ROTATE_MB = 0.000001
TEST_QUEUE_ARCHIVE_ACTIVE_BOUND_BYTES = 128


def _queue_manager_timestamp(days):
    return lane_queue._iso(lane_queue._utcnow() + datetime.timedelta(days=days))


def prepare_queue_test_archive_index(archive):
    while lane_queue.maintain_queue_archive_index_batch(archive)["state"] != "complete":
        pass


def _insert_queue_manager_row(state, created_ts, deadline_ts=None, lease_until=None, attempts=0, max_attempts=3):
    with lane_queue._queue_op() as queue_connection:
        cursor = queue_connection.execute(
            "INSERT INTO lane_queue(intent,task,state,attempts,max_attempts,deadline_ts,lease_until,worker,"
            "created_ts,updated_ts,gate_sig) VALUES(?,?,?,?,?,?,?,?,?,?,'signed-work')",
            (TEST_INTENT, state, state, attempts, max_attempts, deadline_ts, lease_until, "test-worker",
             created_ts, created_ts))
        return cursor.lastrowid


def _queue_manager_state(row_id):
    with lane_queue._queue_op() as queue_connection:
        row = queue_connection.execute("SELECT state,worker FROM lane_queue WHERE id=?", (row_id,)).fetchone()
    return row


def test_reclaim_expired_leases_and_claim_share_the_rule(monkeypatch):
    old = _queue_manager_timestamp(-TEST_OLD_DAYS)
    future = _queue_manager_timestamp(TEST_FUTURE_DAYS)
    pending_id = _insert_queue_manager_row("leased", old, lease_until=old, attempts=1, max_attempts=3)
    failed_id = _insert_queue_manager_row("leased", old, lease_until=old, attempts=3, max_attempts=3)
    live_id = _insert_queue_manager_row("leased", old, lease_until=future, attempts=1, max_attempts=3)
    result = lane_queue.reclaim_expired_leases()
    assert result == {"reclaimed_to_pending": 1, "failed_exhausted": 1}
    assert _queue_manager_state(pending_id) == ("pending", None)
    assert _queue_manager_state(failed_id)[0] == "failed"
    assert _queue_manager_state(live_id) == ("leased", "test-worker")
    _insert_queue_manager_row("leased", old, lease_until=old, attempts=1, max_attempts=3)
    original_reclaim = lane_queue.reclaim_expired_leases
    claim_connections = []

    def recorded_claim_reclaim(connection=None, now=None):
        claim_connections.append(connection)
        return original_reclaim(connection=connection, now=now)

    monkeypatch.setattr(lane_queue, "reclaim_expired_leases", recorded_claim_reclaim)
    lane_queue.lease(1)
    assert any(connection is not None for connection in claim_connections)


def test_stale_retirement_is_archive_first_and_excludes_fresh_terminal_and_live_lease(tmp_path):
    old = _queue_manager_timestamp(-TEST_OLD_DAYS)
    now = _queue_manager_timestamp(0)
    future = _queue_manager_timestamp(TEST_FUTURE_DAYS)
    deadline_id = _insert_queue_manager_row("pending", now, deadline_ts=old)
    age_id = _insert_queue_manager_row("pending", old)
    fresh_id = _insert_queue_manager_row("pending", now, deadline_ts=future)
    done_id = _insert_queue_manager_row("done", now)
    failed_id = _insert_queue_manager_row("failed", now)
    live_lease_id = _insert_queue_manager_row("leased", old, lease_until=future)
    archive = tmp_path / "queue-archive.jsonl"
    prepare_queue_test_archive_index(archive)
    result = lane_queue.purge(retain_days=TEST_RETAIN_DAYS, stale_days=TEST_STALE_DAYS,
                              archive_path=str(archive), chunk=1)
    assert result["stale"] == {"archived": 2, "retired": 2, "deleted": 0}
    archived = [json.loads(line) for line in archive.read_text().splitlines()]
    assert {record["id"] for record in archived} == {deadline_id, age_id}
    assert lane_queue.queue_row_status(deadline_id, str(archive))["disposition"] == "retired"
    assert lane_queue.queue_row_status(deadline_id, str(archive))["reason"] == "stale_deadline"
    assert lane_queue.queue_row_status(age_id, str(archive))["reason"] == "stale_age"
    assert _queue_manager_state(fresh_id)[0] == "pending"
    assert _queue_manager_state(done_id)[0] == "done"
    assert _queue_manager_state(failed_id)[0] == "failed"
    assert _queue_manager_state(live_lease_id)[0] == "leased"
    with lane_queue._queue_op() as queue_connection:
        queue_connection.execute("UPDATE lane_queue SET terminal_ts=? WHERE id IN (?,?)", (old, deadline_id, age_id))
    terminal = lane_queue.purge(retain_days=TEST_RETAIN_DAYS, stale_days=TEST_STALE_DAYS,
                                archive_path=str(archive), chunk=1)
    assert terminal["terminal"] == {"archived": 2, "deleted": 2}
    assert lane_queue.queue_row_status(deadline_id, str(archive))["disposition"] == "retired"
    assert lane_queue.queue_row_status(deadline_id, str(archive))["source"] == "archive"


def test_terminal_retention_archives_deletes_and_reclaims_fixture(tmp_path):
    old = _queue_manager_timestamp(-TEST_OLD_DAYS)
    archive = tmp_path / TEST_ARCHIVE_FILENAME
    row_ids = [_insert_queue_manager_row(state, old) for state in ("done", "failed", "retired")]
    result = lane_queue.purge(retain_days=TEST_RETAIN_DAYS, stale_days=TEST_STALE_DAYS,
                              archive_path=str(archive), chunk=1)
    assert result["terminal"] == {"archived": len(row_ids), "deleted": len(row_ids)}
    assert {json.loads(line)["id"] for line in archive.read_text().splitlines()} == set(row_ids)
    assert all(_queue_manager_state(row_id) is None for row_id in row_ids)
    assert result["reclaim"]["freelist_after"] <= result["reclaim"]["freelist_before"]


def test_terminal_retention_archive_failure_prevents_delete(monkeypatch, tmp_path):
    old = _queue_manager_timestamp(-TEST_OLD_DAYS)
    row_id = _insert_queue_manager_row("failed", old)

    def fail_archive_write(archive_path, records):
        raise OSError("fixture archive refusal")

    monkeypatch.setattr(lane_queue, "_append_durable_queue_archive", fail_archive_write)
    result = lane_queue.purge(retain_days=TEST_RETAIN_DAYS, stale_days=TEST_STALE_DAYS,
                              archive_path=str(tmp_path / TEST_ARCHIVE_FILENAME), chunk=1)
    assert "fixture archive refusal" in result["error"]
    assert _queue_manager_state(row_id)[0] == "failed"


def test_queue_row_status_all_dispositions_and_unknown(tmp_path):
    prepare_queue_test_archive_index(tmp_path / TEST_ARCHIVE_FILENAME)
    now = _queue_manager_timestamp(0)
    statuses = {}
    for state in ("pending", "leased", "done", "failed", "retired"):
        row_id = _insert_queue_manager_row(state, now)
        if state == "retired":
            with lane_queue._queue_op() as queue_connection:
                queue_connection.execute("UPDATE lane_queue SET terminal_reason=? WHERE id=?", ("stale_age", row_id))
        statuses[state] = lane_queue.queue_row_status(row_id, str(tmp_path / "archive.jsonl"))
    assert statuses["pending"]["disposition"] == "queued"
    assert {state: statuses[state]["disposition"] for state in ("leased", "done", "failed", "retired")} == {
        state: state for state in ("leased", "done", "failed", "retired")}
    assert statuses["retired"]["reason"] == "stale_age"
    assert lane_queue.queue_row_status(max(item["id"] for item in statuses.values()) + 1,
                                       str(tmp_path / TEST_ARCHIVE_FILENAME))["disposition"] == "not_found"


def test_queue_row_status_distinguishes_unreadable_archive_from_clean_absence(tmp_path):
    now = _queue_manager_timestamp(0)
    corrupt_absent_id = _insert_queue_manager_row("done", now)
    corrupt_found_id = _insert_queue_manager_row("done", now)
    clean_absent_id = _insert_queue_manager_row("done", now)
    with lane_queue._queue_op() as queue_connection:
        queue_connection.execute("DELETE FROM lane_queue WHERE id IN (?,?,?)",
                                 (corrupt_absent_id, corrupt_found_id, clean_absent_id))
    archive = tmp_path / TEST_ARCHIVE_FILENAME
    prepare_queue_test_archive_index(archive)

    archive.write_text(TEST_CORRUPT_ARCHIVE_LINE + "\n", encoding="utf-8")
    captured_error = io.StringIO()
    with contextlib.redirect_stderr(captured_error):
        unreadable_status = lane_queue.queue_row_status(corrupt_absent_id, str(archive))
    assert unreadable_status == {"id": corrupt_absent_id, "disposition": "indeterminate",
                                 "reason": "archive_unreadable", "undecodable": TEST_UNDECODABLE_LINE_COUNT,
                                 "archive": str(archive)}
    assert "lane_queue.queue_row_status" in captured_error.getvalue()

    archive.write_text(TEST_CORRUPT_ARCHIVE_LINE + "\n" +
                       json.dumps({"id": corrupt_found_id, "state": "done"}) + "\n", encoding="utf-8")
    assert lane_queue.queue_row_status(corrupt_found_id, str(archive))["disposition"] == "done"

    archive.write_text(json.dumps({"id": corrupt_found_id, "state": "done"}) + "\n", encoding="utf-8")
    assert lane_queue.queue_row_status(clean_absent_id, str(archive))["disposition"] == "not_found"


def test_queue_archive_rotation_preserves_all_segments_and_legacy(tmp_path):
    import gzip
    archive = tmp_path / TEST_ARCHIVE_FILENAME
    legacy = archive.with_name(archive.name + ".1")
    legacy.write_text(json.dumps({"id": 101, "state": "done"}) + "\n", encoding="utf-8")
    for row_id in (102, 103):
        archive.write_text(json.dumps({"id": row_id, "state": "failed"}) + "\n", encoding="utf-8")
        lane_queue._bound_archive(str(archive), max_mb=0.000001)
    archive.write_text(json.dumps({"id": 104, "state": "done"}) + "\n", encoding="utf-8")
    prepare_queue_test_archive_index(archive)
    assert json.loads(legacy.read_text(encoding="utf-8"))["id"] == 101
    for number, row_id in ((2, 102), (3, 103)):
        with gzip.open(str(archive) + f".{number}.gz", "rt", encoding="utf-8") as segment:
            assert json.load(segment)["id"] == row_id
    assert [lane_queue.queue_row_status(row_id, str(archive))["disposition"] for row_id in (101, 102, 103, 104)] == [
        "done", "failed", "failed", "done"]


def test_manager_bounded_processing_gates(monkeypatch):
    calls = []

    def recorded_queue_manager_drain(**kwargs):
        calls.append(kwargs)
        return {"ran": 0}

    monkeypatch.setattr(lane_queue, "drain", recorded_queue_manager_drain)
    monkeypatch.setattr(lane_queue, "reclaim_expired_leases",
                        lambda: {"reclaimed_to_pending": 0, "failed_exhausted": 0})
    monkeypatch.setattr(lane_queue, "purge", lambda **kwargs: {"archived": 0, "deleted": 0})
    monkeypatch.setattr(lane_queue, "queue_management_plan",
                        lambda stale_days=None, retain_days=None: {"ready_pending": 0, "expired_leases": [],
                                                                  "stale_live": [], "terminal_retention": []})
    monkeypatch.setattr(lane_queue, "queue_depth", lambda: {"pending": 0, "parked": 0})
    assert lane_queue.manage_queue_tick(execute=True)["process"]["invoked"] is False
    monkeypatch.setattr(lane_queue, "queue_management_plan",
                        lambda stale_days=None, retain_days=None: {"ready_pending": 1, "expired_leases": [],
                                                                  "stale_live": [], "terminal_retention": []})
    monkeypatch.setattr(lane_queue, "_overloaded", lambda ceiling: False)
    monkeypatch.setattr(lane_queue, "queue_depth", lambda: {"pending": 1, "parked": 0})
    report = lane_queue.manage_queue_tick(execute=True)
    assert report["process"]["invoked"] is True
    assert len(calls) == 1 and calls[0]["forever"] is False
    lane_queue.manage_queue_tick(execute=True, process=False)
    assert len(calls) == 1
    monkeypatch.setattr(lane_queue, "_overloaded", lambda ceiling: True)
    lane_queue.manage_queue_tick(execute=True)
    assert len(calls) == 1


def test_queue_manager_cli_exit_contract(monkeypatch):
    monkeypatch.setattr(lane_queue, "manage_queue_tick",
                        lambda **kwargs: {"mode": "dry-run", "plan": {}, "process": {}})
    captured_output = io.StringIO()
    with contextlib.redirect_stdout(captured_output):
        assert cli.manage_lane_queue_cli(["--json"]) == 0
    json.loads(captured_output.getvalue())
    monkeypatch.setattr(lane_queue, "manage_queue_tick",
                        lambda **kwargs: {"mode": "dry-run", "plan": {}, "process": {}, "error": "real failure"})
    assert cli.manage_lane_queue_cli(["--json"]) == 1
    monkeypatch.setattr(lane_queue, "manage_queue_tick",
                        lambda **kwargs: {"mode": "execute", "plan": {}, "process": {},
                                          "maintenance_errors": [{"class": "RuntimeError", "message": "failure"}]})
    assert cli.manage_lane_queue_cli(["--json"]) == 1


def test_periodic_registry_contains_both_bounded_log_jobs():
    jobs = fleet.periodic_launchd_job_registry()
    assert {job["Label"] for job in jobs} == {
        fleet.LEAK_CACHE_REFRESH_LAUNCHD_LABEL,
        fleet.ORPHAN_REAP_LAUNCHD_LABEL,
        fleet.QUEUE_MANAGE_LAUNCHD_LABEL,
        fleet.LANE_LEAK_TRIPWIRE_LAUNCHD_LABEL,
    }
    queue_job = next(job for job in jobs if job["Label"] == fleet.QUEUE_MANAGE_LAUNCHD_LABEL)
    assert queue_job["StartInterval"] == fleet.QUEUE_MANAGE_LAUNCHD_INTERVAL_S
    assert all(argument in queue_job["ProgramArguments"] for argument in fleet.QUEUE_MANAGE_LAUNCHD_COMMAND_ARGUMENTS)
    assert fleet.QUEUE_MANAGE_BOUNDED_LOG_FLAG in queue_job["ProgramArguments"]
    assert str(fleet.config.HOME / fleet.QUEUE_MANAGE_LOG_BASENAME) in queue_job["ProgramArguments"]
    assert queue_job["StandardOutPath"] == queue_job["StandardErrorPath"] == os.devnull


def test_first_queue_manager_install_cleans_without_processing_and_reinstall_is_idempotent(monkeypatch, tmp_path):
    monkeypatch.delenv(fleet.FLEET_TEST_ISOLATION_ENV, raising=False)
    monkeypatch.setattr(fleet.sys, "platform", "darwin")
    monkeypatch.setenv(fleet.host_scheduler.HOST_SCHEDULER_REDIRECT_ENV, str(tmp_path))
    monkeypatch.setattr(fleet.config, "HOME", tmp_path / "spendguard-home")
    clean_calls = []
    monkeypatch.setattr(lane_queue, "manage_queue_tick",
                        lambda **kwargs: clean_calls.append(kwargs) or {"mode": "execute", "process": {}})
    launchctl_calls = []

    def record_queue_scheduler_launchctl(command, **kwargs):
        launchctl_calls.append(command)
        return type("Result", (), {"returncode": 0})()

    scheduler = Mock(wraps=fleet.host_scheduler)
    scheduler.host_scheduler_redirect.return_value = None
    scheduler.run_host_scheduler_command.side_effect = (
        lambda program, *args, **kwargs: record_queue_scheduler_launchctl([program, *args], **kwargs))
    monkeypatch.setattr(fleet, "host_scheduler", scheduler)
    fleet.install_periodic_launchd_fleet_jobs(authority=fleet.host_scheduler.test_host_scheduler_authority())
    queue_plist = tmp_path / (
        fleet.QUEUE_MANAGE_LAUNCHD_LABEL + fleet.FLEET_LAUNCHD_PLIST_SUFFIX)
    emitted = plistlib.loads(queue_plist.read_bytes())
    assert all(argument in emitted["ProgramArguments"] for argument in ("queue-manage", "--execute"))
    assert emitted["ProgramArguments"][0] == sys.executable
    assert emitted["StartInterval"] == fleet.QUEUE_MANAGE_LAUNCHD_INTERVAL_S
    installed_stat = queue_plist.stat()
    fleet.install_periodic_launchd_fleet_jobs(authority=fleet.host_scheduler.test_host_scheduler_authority())
    assert queue_plist.stat().st_mtime_ns == installed_stat.st_mtime_ns
    assert not any(command[1] == "bootout" for command in launchctl_calls)
    assert clean_calls == [{"execute": True, "process": False}]
    emitted["ProgramArguments"].remove("--execute")
    queue_plist.write_bytes(plistlib.dumps(emitted))
    launchctl_calls.clear()
    fleet.install_periodic_launchd_fleet_jobs(authority=fleet.host_scheduler.test_host_scheduler_authority())
    queue_commands = [command for command in launchctl_calls
                      if any(fleet.QUEUE_MANAGE_LAUNCHD_LABEL in argument for argument in command)]
    assert [command[1] for command in queue_commands] == ["bootout", "bootstrap", "kickstart"]
    assert all(argument in plistlib.loads(queue_plist.read_bytes())["ProgramArguments"]
               for argument in ("queue-manage", "--execute"))
    assert clean_calls == [{"execute": True, "process": False}]


def test_fleet_install_guards_skip_clean_pass(monkeypatch):
    clean_calls = []
    monkeypatch.setattr(lane_queue, "manage_queue_tick", lambda **kwargs: clean_calls.append(kwargs))
    monkeypatch.setattr(fleet.sys, "platform", "linux")
    assert fleet.install_periodic_launchd_fleet_jobs() == []
    monkeypatch.setattr(fleet.sys, "platform", "darwin")
    monkeypatch.setenv(fleet.FLEET_TEST_ISOLATION_ENV, "1")
    assert fleet.install_periodic_launchd_fleet_jobs() == []
    assert clean_calls == []


def test_queue_archive_lookup_opens_one_segment_independent_of_history(tmp_path, monkeypatch):
    import gzip
    segment_opens = []
    original_gzip_open = gzip.open

    def count_queue_lookup_gzip_open(*args, **kwargs):
        segment_opens.append(args[0])
        return original_gzip_open(*args, **kwargs)

    for segment_count in TEST_ARCHIVE_SEGMENT_COUNTS:
        archive = tmp_path / (str(segment_count) + TEST_ARCHIVE_FILENAME)
        for row_id in range(1, segment_count + 1):
            archive.write_text(json.dumps({"id": row_id, "state": "done"}) + "\n")
            lane_queue._bound_archive(str(archive), max_mb=TEST_ARCHIVE_ROTATE_MB)
        with monkeypatch.context() as lookup_patch:
            lookup_patch.setattr(gzip, "open", count_queue_lookup_gzip_open)
            segment_opens.clear()
            assert lane_queue.queue_row_status(1, str(archive))["source"] == "archive"
            assert len(segment_opens) == 1


def test_queue_archive_appends_rotate_at_active_byte_bound(tmp_path, monkeypatch):
    import gzip
    archive = tmp_path / TEST_ARCHIVE_FILENAME
    monkeypatch.setattr(lane_queue.config, "HOME", tmp_path)
    monkeypatch.setattr(lane_queue, "QUEUE_ACTIVE_ARCHIVE_MAX_BYTES", TEST_QUEUE_ARCHIVE_ACTIVE_BOUND_BYTES, raising=False)
    records = [{"id": row_id, "state": "done", "task": "x" * 25} for row_id in range(12)]
    lane_queue._append_durable_queue_archive(str(archive), records)
    assert not archive.exists() or archive.stat().st_size < lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES
    assert len(lane_queue._queue_archive_segment_paths(str(archive))) > 1
    opened = []
    original_open = gzip.open

    def count_active_bound_segment_opens(*args, **kwargs):
        opened.append(args[0])
        return original_open(*args, **kwargs)

    monkeypatch.setattr(gzip, "open", count_active_bound_segment_opens)
    assert lane_queue.queue_row_status(records[0]["id"], str(archive))["disposition"] == "done"
    assert len(opened) == 1
    opened.clear()
    assert lane_queue.queue_row_status(records[-1]["id"], str(archive))["disposition"] == "done"
    assert len(opened) <= 1


def test_queue_archive_oversize_refuses_without_changing_evidence(tmp_path, monkeypatch):
    import pytest
    archive = tmp_path / TEST_ARCHIVE_FILENAME
    monkeypatch.setattr(lane_queue.config, "HOME", tmp_path)
    monkeypatch.setattr(lane_queue, "QUEUE_ACTIVE_ARCHIVE_MAX_BYTES", TEST_QUEUE_ARCHIVE_ACTIVE_BOUND_BYTES, raising=False)
    original = b"x" * (lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES + 1)
    archive.write_bytes(original)
    with pytest.raises(OSError, match="bounded owner migration required"):
        lane_queue._append_durable_queue_archive(str(archive), [{"id": 1}])
    assert archive.read_bytes() == original
    assert not lane_queue._queue_archive_segment_paths(str(archive))
    original = b'{"id": 1}\n'
    archive.write_bytes(original)
    with pytest.raises(OSError, match="row exceeds"):
        lane_queue._append_durable_queue_archive(str(archive), [{"id": 2}, {"task": "x" * TEST_QUEUE_ARCHIVE_ACTIVE_BOUND_BYTES}])
    assert archive.read_bytes() == original
    assert not lane_queue._queue_archive_segment_paths(str(archive))


def test_queue_archive_rotates_partial_active_before_append(tmp_path, monkeypatch):
    import gzip
    archive = tmp_path / TEST_ARCHIVE_FILENAME
    monkeypatch.setattr(lane_queue.config, "HOME", tmp_path)
    monkeypatch.setattr(lane_queue, "QUEUE_ACTIVE_ARCHIVE_MAX_BYTES", TEST_QUEUE_ARCHIVE_ACTIVE_BOUND_BYTES, raising=False)
    records = [{"id": row_id, "state": "done", "task": "x" * 38} for row_id in (1, 2)]
    lane_queue._append_durable_queue_archive(str(archive), records[:1])
    assert archive.exists()
    lane_queue._append_durable_queue_archive(str(archive), records[1:])
    segments = lane_queue._queue_archive_segment_paths(str(archive))
    assert len(segments) == 1
    with gzip.open(segments[0], "rb") as stream:
        segment_bytes = stream.read()
    assert len(segment_bytes) <= lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES
    assert json.loads(segment_bytes)["id"] == records[0]["id"]
    assert json.loads(archive.read_text())["id"] == records[1]["id"]


def test_queue_archive_index_corruption_requires_owner_rebuild(tmp_path):
    archive = tmp_path / TEST_ARCHIVE_FILENAME
    archive.write_text(json.dumps({"id": 1, "state": "done"}) + "\n")
    lane_queue._bound_archive(str(archive), max_mb=TEST_ARCHIVE_ROTATE_MB)
    index = lane_queue._queue_archive_index_path(str(archive))
    index.write_bytes(b"invalid index")
    assert lane_queue.queue_row_status(1, str(archive))["disposition"] == "indeterminate"
    prepare_queue_test_archive_index(archive)
    assert lane_queue.queue_row_status(1, str(archive))["source"] == "archive"
    index.unlink()
    assert lane_queue.queue_row_status(1, str(archive))["disposition"] == "indeterminate"
    prepare_queue_test_archive_index(archive)
    assert lane_queue.queue_row_status(1, str(archive))["source"] == "archive"
    assert index.exists()


def test_queue_archive_missing_indexed_segment_is_indeterminate(tmp_path):
    archive = tmp_path / TEST_ARCHIVE_FILENAME
    archive.write_text(json.dumps({"id": 1, "state": "done"}) + "\n")
    lane_queue._bound_archive(str(archive), max_mb=TEST_ARCHIVE_ROTATE_MB)
    segment, _ = lane_queue._queue_archive_index_lookup(str(archive), 1)
    os.unlink(segment)
    assert lane_queue.queue_row_status(1, str(archive))["disposition"] == "indeterminate"


def test_queue_archive_owner_backfills_one_segment_per_pass(tmp_path, monkeypatch):
    import gzip
    monkeypatch.setattr(lane_queue.config, "HOME", tmp_path)
    archive = tmp_path / lane_queue.QUEUE_ARCHIVE_FILENAME
    for row_id in range(1, TEST_ARCHIVE_SEGMENT_COUNTS[0] + 2):
        with gzip.open(str(archive) + f".{row_id}.gz", "wt", encoding="utf-8") as segment:
            segment.write(json.dumps({"id": row_id, "state": "done"}) + "\n")
    index = lane_queue._queue_archive_index_path(str(archive))
    assert lane_queue.maintain_queue_archive_index_batch()["state"] == "backfill"
    assert not index.exists()
    assert lane_queue.maintain_queue_archive_index_batch()["state"] == "backfill"
    assert not index.exists()
    assert lane_queue.maintain_queue_archive_index_batch()["state"] == "complete"
    assert lane_queue._queue_archive_index_lookup(str(archive), 1)[0].endswith(".1.gz")


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style

    def queue_manager_isolated_case(original_case):
        @functools.wraps(original_case)
        def run_queue_manager_isolated_case(*args, **kwargs):
            with lane_queue._queue_op() as queue_connection:
                queue_connection.execute("DELETE FROM lane_queue")
            return original_case(*args, **kwargs)
        return run_queue_manager_isolated_case

    for queue_manager_case_name, queue_manager_case in list(globals().items()):
        if queue_manager_case_name.startswith("test_") and callable(queue_manager_case):
            globals()[queue_manager_case_name] = queue_manager_isolated_case(queue_manager_case)
    raise SystemExit(run_pytest_style(globals()))
