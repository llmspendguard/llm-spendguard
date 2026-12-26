"""Scheduled confirmed removals resume from durable manifest units."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-confirmed-manifest-removal-")

from datetime import datetime, timezone
import os
import sqlite3
from contextlib import ExitStack
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from _private_module_time import private_module_time

from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership, home_reclaim_processing
from spendguard.platform.home_reclaim_allocation_ownership import RECLAIM_STAT_BLOCK_BYTES
from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
from spendguard.platform.home_reclaim_intent_journal import ReclaimIntentJournal
from spendguard.platform.home_reclaim_references import RECLAIM_REMOVING, ReclaimReferenceUnknown
from spendguard.platform.home_reclaim_walk_manifest import ReclaimWalkManifest

DIRECTORY_COUNT = 100
FILES_PER_DIRECTORY = 500
TICK_SECONDS = 0.25
MAX_TICKS = 1000
UNIT_REGRESSION_FILES = 40
MANIFEST_TICK_DEADLINE = 1.0
MANIFEST_REMOVAL_STAT_COUNT = 2
CONFIRMED_CLOCK_UNIT_SECONDS = TICK_SECONDS / FILES_PER_DIRECTORY


def test_manifest_slow_identity_check_defers_unlink():
    from spendguard.platform import home_reclaim_manifest_removal as removal

    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        root = home / "candidate"
        root.mkdir()
        (root / "entry").touch()
        manifest = ReclaimWalkManifest.start(home, root)
        try:
            manifest.list_next_directory()
            manifest.prepare_removal_accounting()
            unit = manifest.deletion_units()
            clock = [0.0]
            calls = [0]
            original_stat = os.stat

            def slow_removal_stat(*args, **kwargs):
                result = original_stat(*args, **kwargs)
                if kwargs.get("dir_fd") is not None:
                    calls[0] += 1
                    if calls[0] == MANIFEST_REMOVAL_STAT_COUNT:
                        clock[0] = MANIFEST_TICK_DEADLINE
                return result

            with patch.object(removal, "time", private_module_time(removal, monotonic=lambda: clock[0])), \
                    patch.object(os, "stat", side_effect=slow_removal_stat), \
                    patch.object(os, "unlink") as unlink:
                try:
                    removal.reclaim_manifest_remove_unit(home, manifest, unit, MANIFEST_TICK_DEADLINE)
                except removal.ReclaimTickDeferred:
                    pass
                else:
                    raise AssertionError("expired identity check must defer before unlink")
                unlink.assert_not_called()
        finally:
            manifest.close_reclaim_walk_manifest()


def test_manifest_directory_unit_commits_intent_and_completion_once():
    from spendguard.platform.home_reclaim_manifest_removal import reclaim_manifest_remove_unit

    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        root = home / "candidate"
        root.mkdir()
        for index in range(UNIT_REGRESSION_FILES):
            (root / str(index)).touch()
        manifest = ReclaimWalkManifest.start(home, root)
        try:
            manifest.list_next_directory()
            manifest.prepare_removal_accounting()
            unit = manifest.deletion_units()
            statements = []
            manifest.connection.set_trace_callback(statements.append)
            reclaim_manifest_remove_unit(home, manifest, unit, None)
            assert all(not (root / str(index)).exists() for index in range(UNIT_REGRESSION_FILES))
            assert sum(statement == "COMMIT" for statement in statements) == 2
        finally:
            manifest.close_reclaim_walk_manifest()


def test_manifest_completes_removed_rows_after_deadline():
    from spendguard.platform import home_reclaim_manifest_removal as removal

    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        root = home / "candidate"
        root.mkdir()
        for index in range(2):
            (root / str(index)).write_bytes(b"allocation")
        manifest = ReclaimWalkManifest.start(home, root)
        try:
            manifest.list_next_directory()
            manifest.prepare_removal_accounting()
            unit = manifest.deletion_units()
            elapsed = [False]
            unlink = os.unlink

            def unlink_then_expire(*args, **kwargs):
                result = unlink(*args, **kwargs)
                elapsed[0] = True
                return result

            with patch.object(os, "unlink", side_effect=unlink_then_expire), \
                 patch.object(removal, "time", private_module_time(removal, monotonic=lambda: 2 if elapsed[0] else 0)):
                try:
                    removal.reclaim_manifest_remove_unit(home, manifest, unit, 1)
                except removal.ReclaimTickDeferred:
                    pass
                else:
                    raise AssertionError("deadline did not defer the remaining work")
            assert len(manifest.deletion_units()) == 1
        finally:
            manifest.close_reclaim_walk_manifest()
CONFIRMED_MOCK_LSOF_RESERVE_SECONDS = 0.0


def test_confirmed_removal_resumes_without_repeated_tree_scans():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        original = home / "distribution-wheels" / "unit"
        original.mkdir(parents=True)
        for number in range(DIRECTORY_COUNT):
            directory = original / str(number)
            directory.mkdir()
            for item in range(FILES_PER_DIRECTORY):
                (directory / str(item)).touch()
        now = datetime.now(timezone.utc)
        policy = home_reclaim._resolved_reclaim_policy(home)
        journal = ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal)
        journal.capture_evidence = capture_reclaim_eligibility(original, "distribution_wheels", policy, now, home)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, "distribution_wheels")
        original.rename(pending)
        journal.entries[0]["confirmed"] = True
        journal.set_reclaim_state(pending, RECLAIM_REMOVING)
        scan = home_reclaim_processing.reclaim_scan_category
        ticks = []
        removed = [0]
        unit_times = []
        phase_times = {}
        atomic_times = {}
        tick_phases = {}
        tick_commits = {}
        sqlite_commits = [0]
        sqlite_connect = sqlite3.connect
        unlink = os.unlink
        list_directory = ReclaimWalkManifest.list_next_directory
        clock = [0.0]

        def count_unlink(*args, **kwargs):
            result = time_unit(unlink, *args, **kwargs)
            if kwargs.get("dir_fd") is not None:
                removed[0] += 1
            return result

        def time_unit(function, *args, **kwargs):
            started = time.monotonic()
            try:
                return function(*args, **kwargs)
            finally:
                clock[0] += CONFIRMED_CLOCK_UNIT_SECONDS
                elapsed = time.monotonic() - started
                unit_times.append(elapsed)
                name = function.__qualname__
                atomic_times[name] = max(atomic_times.get(name, 0), elapsed)

        def reject_repeat_scan(category, paths, *args):
            assert pending not in paths, "confirmed removal was scanned again"
            return scan(category, paths, *args)

        def record_phase(label, function, *args, **kwargs):
            started = time.monotonic()
            try:
                result = function(*args, **kwargs)
                if label in ("record_removal_intents", "commit_removal_rows") and args[1]:
                    tick_commits[label] = tick_commits.get(label, 0) + 1
                return result
            finally:
                elapsed = time.monotonic() - started
                phase_times[label] = max(phase_times.get(label, 0), elapsed)
                tick_phases[label] = tick_phases.get(label, 0) + elapsed

        def trace_tick_sqlite_connection(*args, **kwargs):
            connection = sqlite_connect(*args, **kwargs)

            def count_tick_sqlite_commit(statement):
                if statement.strip().upper() == "COMMIT":
                    sqlite_commits[0] += 1

            connection.set_trace_callback(count_tick_sqlite_commit)
            return connection

        with ExitStack() as stack:
            stack.enter_context(patch.object(time, "monotonic", side_effect=lambda: clock[0]))
            stack.enter_context(patch.object(sqlite3, "connect", side_effect=trace_tick_sqlite_connection))
            stack.enter_context(patch.object(home_reclaim, "RECLAIM_LSOF_RESERVE_SECONDS_DEFAULT",
                                             CONFIRMED_MOCK_LSOF_RESERVE_SECONDS))
            stack.enter_context(patch.object(home_reclaim_allocation_ownership, "_reclaim_lsof_peak_seconds",
                                             CONFIRMED_MOCK_LSOF_RESERVE_SECONDS))
            from spendguard.platform import home_reclaim_mount_snapshot
            from spendguard.platform import home_reclaim_manifest_removal
            from spendguard.platform.home_reclaim_processing import select_reclaim_run_candidates
            targets = ((home_reclaim, "apply_reclaim_audit_maintenance"),
                       (home_reclaim_mount_snapshot, "capture_reclaim_mount_points"),
                       (home_reclaim_allocation_ownership, "verify_reclaim_private_roots"),
                       (ReclaimIntentJournal, "__init__"),
                       (ReclaimIntentJournal, "persist"),
                       (ReclaimIntentJournal, "verify_pending"),
                       (home_reclaim_mount_snapshot, "reclaim_check_mount_boundaries"),
                       (home_reclaim_manifest_removal, "reclaim_manifest_check_open_paths"),
                       (home_reclaim_manifest_removal, "reclaim_manifest_remove_unit"),
                       (ReclaimWalkManifest, "list_next_directory"),
                       (ReclaimWalkManifest, "record_removal_intents"),
                       (ReclaimWalkManifest, "commit_removal_rows"),
                       (ReclaimWalkManifest, "remaining_identities"),
                       (ReclaimWalkManifest, "deletion_units"))
            for owner, name in targets:
                function = getattr(owner, name)
                stack.enter_context(patch.object(owner, name,
                    lambda *a, _n=name, _f=function, **k: record_phase(_n, _f, *a, **k)))
            remove_unit = home_reclaim_manifest_removal.reclaim_manifest_remove_unit
            stack.enter_context(patch.object(home_reclaim_manifest_removal, "reclaim_manifest_remove_unit",
                                             lambda *a, **k: time_unit(remove_unit, *a, **k)))
            del select_reclaim_run_candidates
            for name in ("record_removal_intents", "commit_removal_rows", "remaining_identities"):
                function = getattr(ReclaimWalkManifest, name)
                stack.enter_context(patch.object(ReclaimWalkManifest, name,
                    lambda *a, _f=function, **k: time_unit(_f, *a, **k)))
            stack.enter_context(patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths",
                                            side_effect=lambda *a, **k: record_phase("lsof_mock", set)))
            stack.enter_context(patch.object(os, "unlink", side_effect=count_unlink))
            stack.enter_context(patch.object(ReclaimWalkManifest, "list_next_directory",
                                             lambda *a: record_phase("list_next_directory", time_unit, list_directory, *a)))
            stack.enter_context(patch.object(home_reclaim_processing, "reclaim_scan_category", side_effect=reject_repeat_scan))
            for _ in range(MAX_TICKS):
                tick_phases.clear()
                tick_commits.clear()
                sqlite_commits[0] = 0
                started = clock[0]
                before = removed[0]
                first_unit = len(unit_times)
                report = home_reclaim.run_scheduled_home_reclaim(home=home, deadline_at=started + TICK_SECONDS)
                elapsed = clock[0] - started
                longest_unit = max(unit_times[first_unit:], default=0)
                ticks.append((elapsed, removed[0] - before, longest_unit))
                print(f"tick phases: elapsed={elapsed:.6f} removed={removed[0] - before} "
                      f"SQLite commits={sqlite_commits[0]} removal commits={dict(tick_commits)} "
                      f"{dict(tick_phases)}", flush=True)
                if not pending.exists():
                    break
            else:
                raise AssertionError("confirmed removal failed to finish")
        assert not ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal).entries
        assert len(ticks) > 1
        assert removed[0] == DIRECTORY_COUNT * FILES_PER_DIRECTORY
        assert all(tick_advance <= TICK_SECONDS + longest for tick_advance, _, longest in ticks), (ticks, phase_times, atomic_times)
        print(f"confirmed removal (seconds, files) per tick: {ticks}; largest unit: {max(unit_times):.4f}s; phases: {phase_times}; atomic: {atomic_times}")


def test_confirmed_manifest_unknown_snapshot_is_reported_without_removal():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        original = home / "distribution-wheels" / "unit"
        original.mkdir(parents=True)
        (original / "open").touch()
        now = datetime.now(timezone.utc)
        policy = home_reclaim._resolved_reclaim_policy(home)
        journal = ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal)
        journal.capture_evidence = capture_reclaim_eligibility(original, "distribution_wheels", policy, now, home)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, "distribution_wheels")
        original.rename(pending)
        journal.entries[0]["confirmed"] = True
        journal.set_reclaim_state(pending, RECLAIM_REMOVING)
        scan = home_reclaim_processing.reclaim_scan_category

        def reject_repeat_scan(category, paths, *args):
            assert pending not in paths, "confirmed removal was scanned again"
            return scan(category, paths, *args)

        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths",
                          return_value=ReclaimReferenceUnknown("listing unavailable")), \
             patch.object(home_reclaim_processing, "reclaim_scan_category", side_effect=reject_repeat_scan):
            report = home_reclaim.reclaim_home_artifacts(apply=True, home=str(home), _scheduled=True,
                                                         _deadline_at=time.monotonic() + 30)
        assert pending.exists()
        assert not original.exists()
        assert any(item["path"] == str(pending) and "listing unavailable" in item["reason"]
                   for item in report["refusals"])
        assert ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal).entries


def test_confirmed_removal_recovers_allocation_after_unlink_crash():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        original = home / "distribution-wheels" / "unit"
        original.mkdir(parents=True)
        for name in ("first", "second"):
            (original / name).write_bytes(b"allocation evidence")
        expected = sum((original / name).stat().st_blocks * RECLAIM_STAT_BLOCK_BYTES for name in ("first", "second"))
        now = datetime.now(timezone.utc)
        policy = home_reclaim._resolved_reclaim_policy(home)
        journal = ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal)
        journal.capture_evidence = capture_reclaim_eligibility(original, "distribution_wheels", policy, now, home)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, "distribution_wheels")
        original.rename(pending)
        journal.entries[0]["confirmed"] = True
        journal.set_reclaim_state(pending, RECLAIM_REMOVING)
        unlink = os.unlink
        crashed = [False]

        def crash_after_unlink(path, *args, **kwargs):
            result = unlink(path, *args, **kwargs)
            if kwargs.get("dir_fd") is not None and not crashed[0]:
                crashed[0] = True
                raise RuntimeError("simulated crash after unlink")
            return result

        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()):
            with patch.object(os, "unlink", side_effect=crash_after_unlink):
                try:
                    home_reclaim.reclaim_home_artifacts(apply=True, home=str(home), _scheduled=True,
                                                        _deadline_at=time.monotonic() + 30)
                except RuntimeError as error:
                    assert "simulated crash" in str(error)
            assert crashed[0], "confirmed manifest path did not unlink"
            report = home_reclaim.reclaim_home_artifacts(apply=True, home=str(home), _scheduled=True,
                                                         _deadline_at=time.monotonic() + 30)
        assert not pending.exists()
        assert report["allocated_bytes_of_removed_files"] == expected


def test_confirmed_removal_recovers_credit_after_root_unlink_crash():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        original = home / "distribution-wheels" / "unit"
        original.mkdir(parents=True)
        data = original / "entry"
        data.write_bytes(b"allocation evidence")
        expected = data.stat().st_blocks * RECLAIM_STAT_BLOCK_BYTES
        now = datetime.now(timezone.utc)
        policy = home_reclaim._resolved_reclaim_policy(home)
        journal = ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal)
        journal.capture_evidence = capture_reclaim_eligibility(original, "distribution_wheels", policy, now, home)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, "distribution_wheels")
        original.rename(pending)
        journal.entries[0]["confirmed"] = True
        journal.set_reclaim_state(pending, RECLAIM_REMOVING)
        rmdir = os.rmdir
        crashed = [False]

        def crash_after_root(path, *args, **kwargs):
            result = rmdir(path, *args, **kwargs)
            if path == pending.name and kwargs.get("dir_fd") is not None:
                crashed[0] = True
                raise RuntimeError("simulated crash after root unlink")
            return result

        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()):
            with patch.object(os, "rmdir", side_effect=crash_after_root):
                try:
                    home_reclaim.reclaim_home_artifacts(apply=True, home=str(home), _scheduled=True,
                                                        _deadline_at=time.monotonic() + 30)
                except RuntimeError as error:
                    assert "simulated crash" in str(error)
            assert crashed[0], "confirmed manifest path did not remove the root"
            assert ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal).entries
            report = home_reclaim.reclaim_home_artifacts(apply=True, home=str(home), _scheduled=True,
                                                         _deadline_at=time.monotonic() + 30)
        assert not pending.exists()
        assert report["allocated_bytes_of_removed_files"] == expected
        assert not ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal).entries


def test_confirmed_manifest_refuses_replaced_entry_after_intent():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        original = home / "distribution-wheels" / "unit"
        original.mkdir(parents=True)
        (original / "entry").write_bytes(b"original")
        now = datetime.now(timezone.utc)
        policy = home_reclaim._resolved_reclaim_policy(home)
        journal = ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal)
        journal.capture_evidence = capture_reclaim_eligibility(original, "distribution_wheels", policy, now, home)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, "distribution_wheels")
        original.rename(pending)
        journal.entries[0]["confirmed"] = True
        journal.set_reclaim_state(pending, RECLAIM_REMOVING)
        record = getattr(ReclaimWalkManifest, "record_removal_intents", None)
        changed = [False]

        def replace_after_intent(manifest, intents):
            record(manifest, intents)
            if not changed[0]:
                (pending / "replacement").write_bytes(b"replacement")
                os.replace(pending / "replacement", pending / "entry")
                changed[0] = True

        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()), \
             patch.object(ReclaimWalkManifest, "record_removal_intents", replace_after_intent, create=True):
            report = home_reclaim.reclaim_home_artifacts(apply=True, home=str(home), _scheduled=True,
                                                         _deadline_at=time.monotonic() + 30)
        assert changed[0], "confirmed removal did not persist unlink evidence"
        assert (pending / "entry").read_bytes() == b"replacement"
        assert any(item["path"] == str(pending) for item in report["failures"])
        assert ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal).entries


def test_confirmed_manifest_refuses_open_identity():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        original = home / "distribution-wheels" / "unit"
        original.mkdir(parents=True)
        (original / "open").touch()
        now = datetime.now(timezone.utc)
        policy = home_reclaim._resolved_reclaim_policy(home)
        journal = ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal)
        journal.capture_evidence = capture_reclaim_eligibility(original, "distribution_wheels", policy, now, home)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, "distribution_wheels")
        original.rename(pending)
        journal.entries[0]["confirmed"] = True
        journal.set_reclaim_state(pending, RECLAIM_REMOVING)
        scan = home_reclaim_processing.reclaim_scan_category

        def reject_repeat_scan(category, paths, *args):
            assert pending not in paths, "confirmed removal was scanned again"
            return scan(category, paths, *args)

        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths",
                          return_value={((pending / "open").stat().st_dev, (pending / "open").stat().st_ino)}), \
             patch.object(home_reclaim_processing, "reclaim_scan_category", side_effect=reject_repeat_scan):
            report = home_reclaim.reclaim_home_artifacts(apply=True, home=str(home), _scheduled=True,
                                                         _deadline_at=time.monotonic() + 30)
        assert pending.exists()
        assert not original.exists()
        assert any(item["path"] == str(pending) and "open file" in item["reason"]
                   for item in report["refusals"])
        assert ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal).entries


def test_missing_confirmed_root_without_unlink_evidence_retains_journal():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        original = home / "distribution-wheels" / "unit"
        original.mkdir(parents=True)
        now = datetime.now(timezone.utc)
        policy = home_reclaim._resolved_reclaim_policy(home)
        journal = ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal)
        journal.capture_evidence = capture_reclaim_eligibility(original, "distribution_wheels", policy, now, home)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, "distribution_wheels")
        original.rename(pending)
        journal.entries[0]["confirmed"] = True
        journal.set_reclaim_state(pending, RECLAIM_REMOVING)
        manifest = ReclaimWalkManifest.start(home, pending)
        manifest.list_next_directory()
        journal.entries[0]["walk_cycle"] = manifest.cycle_id
        journal.persist()
        manifest.close_reclaim_walk_manifest()
        pending.rmdir()
        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(apply=True, home=str(home), _scheduled=True,
                                                         _deadline_at=time.monotonic() + 30)
        assert ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal).entries
        assert any(item["path"] == str(pending) for item in report["failures"])


if __name__ == "__main__":
    test_manifest_slow_identity_check_defers_unlink()
    test_manifest_directory_unit_commits_intent_and_completion_once()
    test_manifest_completes_removed_rows_after_deadline()
    test_confirmed_manifest_unknown_snapshot_is_reported_without_removal()
    test_confirmed_manifest_refuses_open_identity()
    test_missing_confirmed_root_without_unlink_evidence_retains_journal()
    test_confirmed_removal_recovers_allocation_after_unlink_crash()
    test_confirmed_removal_recovers_credit_after_root_unlink_crash()
    test_confirmed_manifest_refuses_replaced_entry_after_intent()
    test_confirmed_removal_resumes_without_repeated_tree_scans()
