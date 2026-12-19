"""Regressions for closed artifact units, protection, reporting and apply errors."""
from __future__ import annotations

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-closed-units-")

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from _filesystem_clock_tick import wait_for_filesystem_clock_past_tree

from spendguard.platform import home_reclaim, home_reclaim_intent_journal
from spendguard.manage.token_operations import delegate_jobs

CLOSED_UNIT_CLOCK = datetime(2026, 11, 17, tzinfo=timezone.utc)
CLOSED_UNIT_OLD = CLOSED_UNIT_CLOCK - timedelta(days=30)
CLOSED_UNIT_PAYLOAD = b"closed-unit-test-payload"


def closed_reclaim_diagnostic_check(label, conditions, evidence):
    failed = [name for name, passed in conditions.items() if not passed]
    if failed:
        print(f"FAIL {label}: failed conditions: {', '.join(failed)}")
        for name, value in evidence.items():
            print(f"  {name}: {value!r}")
    return not failed


def make_closed_reclaim_unit(home, name, state, *, recent=False):
    unit = home / "delegate-executions" / name
    (unit / "nested").mkdir(parents=True)
    (unit / "state.json").write_text(json.dumps({"execution_id": name, "state": state}))
    (unit / "nested" / "fixture.json").write_bytes(CLOSED_UNIT_PAYLOAD)
    instant = CLOSED_UNIT_CLOCK if recent else CLOSED_UNIT_OLD
    for entry in [unit, *unit.rglob("*")]:
        os.utime(entry, (instant.timestamp(), instant.timestamp()), follow_symlinks=False)
    return unit


def closed_reclaim_report(home, *, apply=False):
    return home_reclaim.reclaim_home_artifacts(home=str(home), apply=apply, now_utc=CLOSED_UNIT_CLOCK.isoformat())


def closed_reclaim_checks():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        old = make_closed_reclaim_unit(home, "settled", "success")
        dangling = make_closed_reclaim_unit(home, "dangling", "success")
        (dangling / "missing-link").symlink_to("missing-target")
        os.utime(dangling / "missing-link", (CLOSED_UNIT_OLD.timestamp(), CLOSED_UNIT_OLD.timestamp()), follow_symlinks=False)
        os.utime(dangling, (CLOSED_UNIT_OLD.timestamp(), CLOSED_UNIT_OLD.timestamp()))
        recent = make_closed_reclaim_unit(home, "recent", "success", recent=True)
        recent_again = make_closed_reclaim_unit(home, "recent-again", "success", recent=True)
        late = make_closed_reclaim_unit(home, "late-write", "success")
        os.utime(late / "nested" / "fixture.json", (CLOSED_UNIT_CLOCK.timestamp(), CLOSED_UNIT_CLOCK.timestamp()))
        pending = make_closed_reclaim_unit(home, ".reclaim-pending-interrupted", "success")
        running = make_closed_reclaim_unit(home, "running", "running")
        job_unit = make_closed_reclaim_unit(home, "job-reference", "success")
        unknown = make_closed_reclaim_unit(home, "unknown", "success")
        (unknown / "state.json").write_text("{")
        os.utime(unknown, (CLOSED_UNIT_OLD.timestamp(), CLOSED_UNIT_OLD.timestamp()))
        disk_before = sum(path.lstat().st_size for unit in (old, dangling)
                          for path in [unit, *unit.rglob("*")])
        protected_paths = [home / name for name in home_reclaim.RECLAIM_DEFAULT_PROTECTION["exact_names"]]
        protected_paths += [home / name / "protected" for name in
                            home_reclaim.RECLAIM_DEFAULT_PROTECTION["protected_directories"]]
        protected_paths += [home / "router_state.json", home / "router_state.json~"]
        for live in protected_paths:
            live.parent.mkdir(parents=True, exist_ok=True)
            if live.name == delegate_jobs.DELEGATE_JOBS_DATABASE_FILENAME:
                with sqlite3.connect(live) as connection:
                    delegate_jobs._ensure_delegate_jobs_schema(connection)
                    connection.execute(
                        "INSERT INTO delegate_jobs (job_id, created_ts, updated_ts, state, kind, "
                        "task_fingerprint, cwd, dirty_before, execution_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("fixture", CLOSED_UNIT_CLOCK.isoformat(), CLOSED_UNIT_CLOCK.isoformat(),
                         delegate_jobs.DELEGATE_JOB_RUNNING_STATE, "fixture", "fixture", str(home), "", job_unit.name),
                    )
            else:
                live.write_bytes(CLOSED_UNIT_PAYLOAD)
        protected_contents = {live: live.read_bytes() for live in protected_paths}
        wait_for_filesystem_clock_past_tree(home, old, dangling, recent, recent_again, late, pending, running, job_unit, unknown)
        # No lsof processes own the isolated test paths.
        with patch("spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths", return_value=set()):
            preview = closed_reclaim_report(home)
            category = preview["categories"]["delegate_executions"]
            checks = {
                "H1 nested JSON accepted": str(old) in category["items"],
                "H3 dangling link accepted": str(dangling) in category["items"],
                "H4 running and under-age refused": all(
                    any(entry["path"] == str(unit) and reason in entry["reason"]
                        for entry in preview["refusals"])
                    for unit, reason in ((running, "unsettled execution: running"),
                                         (job_unit, "unsettled delegate job: running"),
                                         (recent, "under age bound"), (recent_again, "under age bound"),
                                         (late, "under age bound"))),
                "H6 store byte and reason summary": all(
                    key in category for key in ("held_bytes", "eligible_bytes", "refused_bytes", "reasons", "could_not_evaluate")),
            }
            units = (old, dangling, recent, recent_again, late, pending, running, job_unit, unknown)
            unit_sizes = {unit: sum(entry.lstat().st_size for entry in [unit, *unit.rglob("*")]) for unit in units}
            label = "H6 exact byte summary"
            checks[label] = closed_reclaim_diagnostic_check(label, {
                "held bytes": category["held_bytes"] == sum(unit_sizes.values()),
                "eligible bytes": category["eligible_bytes"] == unit_sizes[old] + unit_sizes[dangling],
                "refused bytes": category["refused_bytes"] == sum(unit_sizes[unit] for unit in units if unit not in (old, dangling)),
            }, {"category": category, "unit sizes": unit_sizes})
            label = "unknown owner is counted and preserved"
            checks[label] = closed_reclaim_diagnostic_check(label, {
                "unknown owner counted": category.get("could_not_evaluate", 0) >= 1,
                "unknown owner refusal": any(entry["path"] == str(unknown) and "delegate reference evidence unavailable" in entry["reason"]
                                             for entry in preview["refusals"]),
            }, {"category": category, "unknown path": unknown, "refusals": preview["refusals"]})
            protection_policy = home_reclaim._resolved_reclaim_policy(home)
            protection_policy["ephemeral"] = {}
            protection_policy["caches"] = {"selected_home": {"dirname": ".", "enabled": True}}
            protection_policy["rotated_logs"] = {"enabled": False}
            protection_policy["state_snapshots"] = {"enabled": False}
            with patch.object(home_reclaim, "_resolved_reclaim_policy", return_value=protection_policy):
                protection_report = closed_reclaim_report(home)
            selected_protected = {path if path.parent == home else path.parent for path in protected_paths}
            protected = {Path(entry["path"]) for entry in protection_report["refusals"]}
            applied = closed_reclaim_report(home, apply=True)
            disk_after = sum(path.lstat().st_size for unit in (old, dangling) if unit.exists()
                             for path in [unit, *unit.rglob("*")])
            label = "H1/H3 apply removes units and frees bytes"
            checks[label] = closed_reclaim_diagnostic_check(label, {
                "disk_before > disk_after": disk_before > disk_after,
                "old removed": not old.exists(),
                "dangling removed": not dangling.exists(),
                "freed_bytes meets payload size": applied["freed_bytes"] >= len(CLOSED_UNIT_PAYLOAD) * 2,
            }, {"disk_before": disk_before, "disk_after": disk_after,
                "file existence": {str(unit): unit.exists() for unit in (old, dangling)},
                "freed_bytes": applied["freed_bytes"], "apply report": applied})
            label = "unjournaled pending name is refused"
            checks[label] = closed_reclaim_diagnostic_check(label, {
                "late survives": late.exists(), "pending survives": pending.exists(),
                "pending refusal": any(entry["path"] == str(pending) and "could not evaluate" in entry["reason"]
                                       for entry in applied["refusals"]),
            }, {"file existence": {str(unit): unit.exists() for unit in (late, pending)}, "refusals": applied["refusals"]})
            label = "H2 live state survives"
            checks[label] = closed_reclaim_diagnostic_check(label, {
                "protected paths refused": selected_protected <= protected,
                "protected contents unchanged": all(live.read_bytes() == protected_contents[live] for live in protected_paths),
            }, {"expected protected": selected_protected, "actual protected": protected,
                "protected contents": protected_contents})
            checks["H4 referenced units survive"] = all(unit.exists() for unit in (running, job_unit, recent, unknown))
        return checks


def closed_reclaim_cli_failure_checks():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        wheel = home / "distribution-wheels" / "test.whl"
        wheel.parent.mkdir()
        wheel.write_bytes(CLOSED_UNIT_PAYLOAD)
        other = wheel.parent / "other.whl"
        other.write_bytes(CLOSED_UNIT_PAYLOAD)
        original_unlink = os.unlink
        def fail_one_unlink(path, *args, **kwargs):
            if isinstance(path, str) and path.endswith("-" + wheel.name):
                raise PermissionError("forced deletion failure")
            return original_unlink(path, *args, **kwargs)
        wait_for_filesystem_clock_past_tree(home, wheel, other)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("os.unlink", fail_one_unlink), redirect_stdout(stdout), redirect_stderr(stderr):
            status = home_reclaim.run_home_reclaim_cli(apply=True, home=str(home))
        byte_text = stdout.getvalue().partition("allocated bytes of removed files ")[2].partition(";")[0]
        parsed_bytes = int(byte_text) if byte_text.isdecimal() else None
        label = "H5 failure exits nonzero and names path and reason on stderr"
        checks = {label: closed_reclaim_diagnostic_check(label, {
            "exit code nonzero": status != 0,
            "stderr names wheel": str(wheel) in stderr.getvalue(),
            "stderr names deletion failure": "forced deletion failure" in stderr.getvalue(),
            "other wheel removed": not other.exists(),
        }, {"exit code": status, "file existence": {str(path): path.exists() for path in (wheel, other)},
            "stderr": stderr.getvalue(), "stdout": stdout.getvalue(), "parsed freed bytes": parsed_bytes})}
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = home_reclaim.run_home_reclaim_cli(apply=True, home=str(home))
        output = stdout.getvalue()
        byte_text = output.partition("allocated bytes of removed files ")[2].partition(";")[0]
        parsed_bytes = int(byte_text) if byte_text.isdecimal() else None
        label = "H5 successful apply exits zero and frees bytes"
        checks[label] = closed_reclaim_diagnostic_check(label, {
            "exit code zero": status == 0,
            "wheel removed": not wheel.exists(),
            "stderr empty": not stderr.getvalue(),
            "stdout does not report zero allocated bytes": "allocated bytes of removed files 0" not in output,
        }, {"exit code": status, "file existence": {str(path): path.exists() for path in (wheel, other)},
            "stderr": stderr.getvalue(), "stdout": output, "parsed freed bytes": parsed_bytes})
        checks["H6 CLI prints store byte summary"] = all(
            word in stdout.getvalue().lower() for word in ("distribution_wheels", "held", "eligible", "refused"))
        return checks


def closed_reclaim_dirty_worktree_check():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        home = root / "home"
        home.mkdir()
        repository = root / "repository"
        repository.mkdir()
        git_env = {**os.environ, "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1"}
        def git(*arguments):
            return subprocess.run(["git", "-C", str(repository), *arguments], env=git_env,
                                  capture_output=True, text=True, check=True)
        git("init")
        (repository / "tracked").write_bytes(CLOSED_UNIT_PAYLOAD)
        git("add", "tracked")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@invalid", "commit", "-m", "fixture")
        worktree = home / "delegate-worktrees" / "dirty"
        worktree.parent.mkdir()
        git("worktree", "add", "--detach", str(worktree))
        (worktree / "tracked").write_bytes(CLOSED_UNIT_PAYLOAD + CLOSED_UNIT_PAYLOAD)
        os.utime(worktree, (CLOSED_UNIT_OLD.timestamp(), CLOSED_UNIT_OLD.timestamp()))
        with patch("spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths", return_value=set()):
            report = closed_reclaim_report(home, apply=True)
        label = "H4 registered dirty worktree refused and survives"
        return {label: closed_reclaim_diagnostic_check(label, {
            "worktree survives": worktree.exists(),
            "dirty worktree refusal": any(entry["path"] == str(worktree) and "registered worktree has uncommitted work" in entry["reason"]
                                          for entry in report["refusals"]),
        }, {"worktree": worktree, "exists": worktree.exists(), "report": report})}


def closed_reclaim_registered_pending_check():
    from spendguard.platform.home_reclaim_processing import delete_reclaim_candidate
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        repository = root / "repository"
        repository.mkdir()
        git_env = {**os.environ, "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1"}
        def git(*arguments):
            return subprocess.run(["git", "-C", str(repository), *arguments], env=git_env,
                                  capture_output=True, text=True, check=True)
        git("init")
        (repository / "tracked").write_bytes(CLOSED_UNIT_PAYLOAD)
        git("add", "tracked")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@invalid", "commit", "-m", "fixture")
        worktree = root / "worktree"
        git("worktree", "add", "--detach", str(worktree))
        journal = home_reclaim_intent_journal.ReclaimIntentJournal(root, CLOSED_UNIT_CLOCK, home_reclaim.HomeReclaimRefusal)
        from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
        policy = home_reclaim._resolved_reclaim_policy(root)
        wait_for_filesystem_clock_past_tree(root, worktree)
        journal.capture_evidence = capture_reclaim_eligibility(worktree, 'delegate_worktrees', {'ephemeral': {}}, CLOSED_UNIT_CLOCK)
        journal.capture_gate_context = (root, policy, CLOSED_UNIT_CLOCK, home_reclaim.HomeReclaimRefusal)
        with patch("spendguard.platform.home_reclaim_processing.reclaim_unlink_pending_tree", return_value=(0, OSError("interrupted"))), \
             patch("spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths", return_value={root}):
            try:
                delete_reclaim_candidate("delegate_worktrees", worktree, journal, home_reclaim.RECLAIM_LSOF_EXECUTABLE_DEFAULT)
            except OSError:
                pass
        pending = Path(journal.entries[0]["pending"])
        interrupted = pending.exists() and not worktree.exists()
        journal = home_reclaim_intent_journal.ReclaimIntentJournal(root, CLOSED_UNIT_CLOCK, home_reclaim.HomeReclaimRefusal)
        from spendguard.platform.home_reclaim_allocation_ownership import RECLAIM_STAT_BLOCK_BYTES
        expected = sum(item.lstat().st_blocks * RECLAIM_STAT_BLOCK_BYTES for item in pending.rglob('*')
                       if item.is_file() and not item.is_symlink() and item.lstat().st_nlink == 1)
        with patch("spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths", return_value={root}):
            credited, error, pruned = delete_reclaim_candidate("delegate_worktrees", pending, journal, home_reclaim.RECLAIM_LSOF_EXECUTABLE_DEFAULT)
        listing = git("worktree", "list", "--porcelain").stdout
        label = "registered worktree pending removal recovers"
        return {label: closed_reclaim_diagnostic_check(label, {
            "interrupted": interrupted, "pending removed": not pending.exists(), "no error": error is None,
            "pruned": pruned, "credited equals expected": credited == expected,
            "worktree absent from listing": str(worktree) not in listing,
            "pending absent from listing": str(pending) not in listing,
        }, {"interrupted": interrupted, "pending exists": pending.exists(), "error": error, "pruned": pruned,
            "credited": credited, "expected": expected, "worktree": worktree, "pending": pending, "listing": listing})}


def closed_reclaim_journal_recovery_check():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        unit = make_closed_reclaim_unit(home, "interrupted", "success")
        wait_for_filesystem_clock_past_tree(home, unit)
        with patch("spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths", return_value=set()):
            with patch("spendguard.platform.home_reclaim_processing.reclaim_unlink_pending_tree", return_value=(0, OSError("interrupted"))):
                first = closed_reclaim_report(home, apply=True)
            pending = Path(first["failures"][0]["path"]).parent / next(
                name.name for name in unit.parent.iterdir() if name.name.startswith(".reclaim-pending-"))
            was_interrupted = bool(first["failures"]) and pending.exists()
            second = closed_reclaim_report(home, apply=True)
        journal = home_reclaim_intent_journal.ReclaimIntentJournal(home, CLOSED_UNIT_CLOCK, home_reclaim.HomeReclaimRefusal)
        label = "journaled pending recovered by later run"
        return {label: closed_reclaim_diagnostic_check(label, {
            "was interrupted": was_interrupted, "pending removed": not pending.exists(),
            "no second failures": not second["failures"], "journal empty": not journal.entries,
        }, {"was interrupted": was_interrupted, "pending": pending, "pending exists": pending.exists(),
            "first report": first, "second report": second, "journal entries": journal.entries})}


def closed_reclaim_run_lock_check():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        with home_reclaim_intent_journal.reclaim_run_lock(home, home_reclaim.HomeReclaimRefusal):
            try:
                closed_reclaim_report(home, apply=True)
            except home_reclaim.HomeReclaimRefusal as error:
                return {"concurrent reclaim refuses by name": "another reclaim run is active" in str(error)}
        return {"concurrent reclaim refuses by name": False}


def closed_reclaim_stale_intent_check():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        unit = make_closed_reclaim_unit(home, "stale", "success")
        pending = unit.with_name(".reclaim-pending-" + unit.name)
        journal = home_reclaim_intent_journal.ReclaimIntentJournal(home, CLOSED_UNIT_CLOCK, home_reclaim.HomeReclaimRefusal)
        journal.record_reclaim_intent(unit, pending)
        unit.rename(home / "kept-original")
        pending.mkdir()
        marker = pending / "replacement"
        marker.write_text("preserve")
        with patch("spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths", return_value=set()):
            report = closed_reclaim_report(home, apply=True)
        label = "stale journal intent refuses replacement"
        return {label: closed_reclaim_diagnostic_check(label, {
            "marker survives": marker.exists(), "refusals present": bool(report["refusals"]),
        }, {"marker": marker, "marker exists": marker.exists(), "report": report})}


def main():
    checks = {**closed_reclaim_checks(), **closed_reclaim_cli_failure_checks(), **closed_reclaim_dirty_worktree_check(),
              **closed_reclaim_registered_pending_check(), **closed_reclaim_run_lock_check(),
              **closed_reclaim_journal_recovery_check(), **closed_reclaim_stale_intent_check()}
    for label, passed in checks.items():
        print(f"{'OK' if passed else 'FAIL'} {label}")
    return int(not all(checks.values()))


if __name__ == "__main__":
    raise SystemExit(main())
