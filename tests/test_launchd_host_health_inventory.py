"""Launchd health uses only fixture plists and a fake launchctl, never the host domain."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-launchd-host-health-inventory-")
import os
import pathlib
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import atexit
from unittest import mock

isolated_state_home = tempfile.mkdtemp(prefix="launchd-health-state-")
atexit.register(shutil.rmtree, isolated_state_home, ignore_errors=True)
os.environ["SPENDGUARD_HOME"] = isolated_state_home

from spendguard.platform import fleet, host_scheduler_boundary, schedule
from spendguard.platform.fleet import launchd_host_health

FIXTURE_INTERVAL_SECONDS = 60
FIXTURE_OLD_SECONDS = 86400 * 365
# Allow process startup to complete even when the host is heavily loaded.
FIXTURE_SPAWN_TIMEOUT_SECONDS = 30
FIXTURE_EXIT_CONFIG = 78
FIXTURE_UID = os.getuid()
FIXTURE_LOG_CONTENT = '{"errors": []}\n'


def exercise_launchd_health_read_boundary():
    label = "fixture/--mutation"
    with mock.patch.dict(os.environ, {host_scheduler_boundary.HOST_SCHEDULER_REDIRECT_ENV: ""}), \
            mock.patch.object(host_scheduler_boundary.subprocess, "run") as run:
        host_scheduler_boundary.read_launchd_job_print(FIXTURE_UID, label, FIXTURE_SPAWN_TIMEOUT_SECONDS)
        run.assert_called_once_with(["launchctl", "print", f"gui/{FIXTURE_UID}/{label}"],
                                    capture_output=True, text=True, timeout=FIXTURE_SPAWN_TIMEOUT_SECONDS, check=False)
        for timeout in (0, float("inf"), float("nan")):
            try:
                host_scheduler_boundary.read_launchd_job_print(FIXTURE_UID, label, timeout)
            except ValueError:
                pass
            else:
                raise AssertionError("unbounded launchd read accepted")
        with mock.patch.dict(os.environ, {host_scheduler_boundary.HOST_SCHEDULER_REDIRECT_ENV: "fixture"}):
            try:
                host_scheduler_boundary.read_launchd_job_print(FIXTURE_UID, label, FIXTURE_SPAWN_TIMEOUT_SECONDS)
            except host_scheduler_boundary.HostSchedulerExecutionRefused:
                pass
            else:
                raise AssertionError("redirected launchd read executed")
        run.assert_called_once()


def exercise_launchd_host_health_inventory():
    with tempfile.TemporaryDirectory() as temporary:
        root = pathlib.Path(temporary)
        agents = root / "agents"
        agents.mkdir()
        binary = root / "launchctl"
        binary.write_text(
            f"#!{shutil.which('sh')}\n"
            "printf 'last exit code = %s\\n' \"$FIXTURE_EXIT\"\n"
        )
        binary.chmod(0o755)
        log = root / fleet.ORPHAN_REAP_LOG_BASENAME
        log.write_text(FIXTURE_LOG_CONTENT)
        label = fleet.ORPHAN_REAP_LAUNCHD_LABEL
        document = {"Label": label, "ProgramArguments": [sys.executable, fleet.ORPHAN_REAP_BOUNDED_LOG_FLAG, str(log)],
                    "StartInterval": FIXTURE_INTERVAL_SECONDS}
        plist = agents / f"{label}.plist"
        plist.write_bytes(plistlib.dumps(document))
        # CoreFoundation accepts double hyphens inside XML comments, unlike expat.
        comment_plist = plist.read_bytes().replace(b"<dict>", b"<!-- --http -->\n<dict>", 1)
        if sys.platform == "darwin":
            plist.write_bytes(comment_plist)
            subprocess.run([shutil.which(fleet.LAUNCHD_HEALTH_PLUTIL_COMMAND), "-lint", str(plist)],
                           check=True, capture_output=True)
        environment = {"PATH": os.pathsep.join((str(root), os.environ.get("PATH", ""))), "FIXTURE_EXIT": "0",
                       host_scheduler_boundary.HOST_SCHEDULER_REDIRECT_ENV: str(root)}
        now = time.time()
        def run_fixture_scheduler(program, *arguments, **kwargs):
            assert program == "launchctl" and arguments[0] == "print"
            return subprocess.run([str(binary), *arguments], **kwargs)

        with mock.patch.dict(os.environ, environment), \
                mock.patch.object(host_scheduler_boundary, "run_host_scheduler_command",
                                  side_effect=run_fixture_scheduler):
            def inspect_fixture():
                report = launchd_host_health(agents_dir=agents, uid=FIXTURE_UID, now=now,
                                             timeout=FIXTURE_SPAWN_TIMEOUT_SECONDS)
                return next(job for job in report["jobs"] if job["label"] == label)

            fresh = inspect_fixture()
            assert fresh["status"] == "UNKNOWN", fresh
            corrupt_label = label.rpartition(".")[0] + ".fixture-corrupt"
            corrupt = agents / f"{corrupt_label}.plist"
            corrupt.write_bytes(b"<plist><dict><invalid")
            unrelated = agents / "unrelated.plist"
            unrelated.write_bytes(corrupt.read_bytes())
            report = launchd_host_health(agents_dir=agents, uid=FIXTURE_UID, now=now,
                                         timeout=FIXTURE_SPAWN_TIMEOUT_SECONDS)
            jobs = {job["label"]: job for job in report["jobs"]}
            assert report["status"] == "RED" and jobs[label]["status"] == "UNKNOWN", report
            assert jobs[corrupt_label]["status"] == "UNKNOWN" and "plist unavailable:" in jobs[corrupt_label]["detail"], report
            assert unrelated.stem not in jobs, report
            corrupt.unlink()
            report = launchd_host_health(agents_dir=agents, uid=FIXTURE_UID, now=now,
                                         timeout=FIXTURE_SPAWN_TIMEOUT_SECONDS)
            assert report["status"] == "RED" and jobs[label]["status"] == "UNKNOWN", report
            unrelated.unlink()
            os.environ["FIXTURE_EXIT"] = str(FIXTURE_EXIT_CONFIG)
            failed = inspect_fixture()
            assert failed["status"] == "RED" and "78" in str(failed), failed
            os.environ["FIXTURE_EXIT"] = "0"
            os.utime(log, (now - FIXTURE_OLD_SECONDS, now - FIXTURE_OLD_SECONDS))
            stale = inspect_fixture()
            assert stale["status"] == "RED", stale
            os.utime(log, (now, now))
            document["ProgramArguments"][0] = str(root / "missing")
            plist.write_bytes(plistlib.dumps(document))
            missing = inspect_fixture()
            assert missing["status"] == "RED", missing
            document["ProgramArguments"][0] = sys.executable
            plist.write_bytes(plistlib.dumps(document))
            with mock.patch.object(host_scheduler_boundary, "read_launchd_job_print",
                                   side_effect=subprocess.TimeoutExpired("launchctl", FIXTURE_SPAWN_TIMEOUT_SECONDS)):
                unknown = inspect_fixture()
            assert unknown["status"] == "UNKNOWN", unknown
            extra_label = label.rpartition(".")[0] + ".fixture-calendar"
            calendar = {"Label": extra_label, "ProgramArguments": [sys.executable],
                        "StartCalendarInterval": {"Hour": 3, "Minute": 15}}
            (agents / f"{extra_label}.plist").write_bytes(plistlib.dumps(calendar))
            sync_log = root / "sync.log"
            sync_log.write_text("sync: {'skipped': 'not due'}\n")
            sync = {"Label": schedule.LABEL, "ProgramArguments": [sys.executable],
                    "StartInterval": FIXTURE_INTERVAL_SECONDS, "StandardOutPath": str(sync_log)}
            (agents / f"{schedule.LABEL}.plist").write_bytes(plistlib.dumps(sync))
            jobs = {job["label"]: job for job in
                    launchd_host_health(agents_dir=agents, uid=FIXTURE_UID, now=now,
                                        timeout=FIXTURE_SPAWN_TIMEOUT_SECONDS)["jobs"]}
            assert {label, extra_label, schedule.LABEL} <= jobs.keys(), jobs
            assert jobs[extra_label]["status"] == "UNKNOWN", jobs[extra_label]
            assert jobs[extra_label]["interval_seconds"] == 24 * 60 * 60, jobs[extra_label]
            assert jobs[schedule.LABEL].get("skip") == "not due", jobs[schedule.LABEL]


def test_tripwire_launchd_exit_meanings():
    with tempfile.TemporaryDirectory() as temporary:
        root = pathlib.Path(temporary)
        with mock.patch.object(fleet.config, 'HOME', root):
            _exercise_tripwire_launchd_exit_meanings(root)


def _exercise_tripwire_launchd_exit_meanings(root):
        declaration = next(job for job in fleet.periodic_launchd_job_registry()
                           if job['Label'] == fleet.LANE_LEAK_TRIPWIRE_LAUNCHD_LABEL)
        document = {'Label': declaration['Label'], 'ProgramArguments': [sys.executable],
                    'StartInterval': FIXTURE_INTERVAL_SECONDS}
        (root / (document['Label'] + '.plist')).write_bytes(plistlib.dumps(document))
        outcomes = []
        for code in (1, 2, 3):
            with mock.patch.object(fleet, 'launchd_health_exit_and_pid', return_value=(code, None, None)):
                report = launchd_host_health(agents_dir=root, uid=FIXTURE_UID)
            outcomes.append(next(job for job in report['jobs'] if job['label'] == declaration['Label']))
        assert outcomes[0]['status'] == 'RED' and 'protected-lane leak found' in outcomes[0]['detail'], outcomes
        assert outcomes[1]['status'] == 'UNKNOWN' and 'inconclusive' in outcomes[1]['detail'], outcomes
        assert outcomes[2]['status'] == 'UNKNOWN' and 'could not determine' in outcomes[2]['detail'], outcomes
        for outcome in outcomes:
            assert str(fleet.config.HOME / fleet.LANE_LEAK_TRIPWIRE_LOG_BASENAME) in outcome['detail'], outcome
            assert fleet.LANE_LEAK_TRIPWIRE_LAUNCHD_COMMAND_ARGUMENTS[0] in outcome['detail'], outcome




def test_missing_declared_refresh_is_red():
    import spendguard
    assert pathlib.Path(spendguard.__file__).resolve().is_relative_to(pathlib.Path(__file__).resolve().parents[1] / 'src')
    with tempfile.TemporaryDirectory() as temporary:
        root = pathlib.Path(temporary)
        declaration = next(job for job in fleet.periodic_launchd_job_registry()
                           if job['Label'] == fleet.LEAK_CACHE_REFRESH_LAUNCHD_LABEL)
        for job in fleet.periodic_launchd_job_registry():
            if job['Label'] != declaration['Label']:
                (root / (job['Label'] + '.plist')).write_bytes(plistlib.dumps({
                    'Label': job['Label'], 'ProgramArguments': [sys.executable]}))
        (root / (schedule.LABEL + '.plist')).write_bytes(plistlib.dumps({
            'Label': schedule.LABEL, 'ProgramArguments': [sys.executable]}))
        report = launchd_host_health(agents_dir=root, uid=FIXTURE_UID)
        missing = next((job for job in report['jobs'] if job['label'] == declaration['Label']), None)
        assert missing is not None, 'declared refresh job missing from inventory'
        assert missing['status'] == 'RED' and 'not installed' in missing['detail']
        assert declaration['InstallCommand'] in missing['detail']



def test_launchd_generic_failure_reports_declared_log_and_check_command():
    log_path = pathlib.Path(isolated_state_home) / fleet.ORPHAN_REAP_LOG_BASENAME
    check_command = "fixture-check-command"
    declaration = {"LogPath": str(log_path), "CheckCommand": check_command}
    plist = {"ProgramArguments": [sys.executable], "StartInterval": FIXTURE_INTERVAL_SECONDS}
    with mock.patch.object(fleet, "launchd_health_exit_and_pid", return_value=(1, None, None)):
        result = fleet.launchd_health_inspect_job(
            fleet.ORPHAN_REAP_LAUNCHD_LABEL, plist, FIXTURE_UID, time.time(),
            FIXTURE_SPAWN_TIMEOUT_SECONDS, declaration)
    assert str(log_path) in result["detail"]
    assert check_command in result["detail"]


def test_launchd_receipt_inventory_works_without_checkout_scripts():
    with mock.patch.object(fleet, "load_protected_lane_tripwire_module", side_effect=FileNotFoundError):
        result = fleet.launchd_receipt_health()
    assert "check failed (FileNotFoundError)" not in result


def test_launchd_receipt_separates_statuses_and_reasons():
    jobs = [{"label": "failed", "status": "RED", "detail": "exit 1"},
            {"label": "uncertain", "status": "UNKNOWN", "detail": "not loaded"}]
    with mock.patch.object(fleet, "launchd_host_health", return_value={"status": "RED", "jobs": jobs}):
        receipt = fleet.launchd_receipt_health()
    assert "RED: failed (exit 1)" in receipt, receipt
    assert "UNKNOWN: uncertain (not loaded)" in receipt, receipt


def test_launchd_live_keepalive_and_prior_failure():
    plist = {"ProgramArguments": [sys.executable], "KeepAlive": True}
    for output, expected in (("pid = 123\nruns = 1\n", "UNKNOWN"),
                             ("pid = 123\nruns = 2\nlast exit code = 0\n", "UNKNOWN"),
                             ("pid = 123\nruns = 4\nlast exit code = 1\n", "RED")):
        completed = subprocess.CompletedProcess([], 0, output, "")
        with mock.patch.object(host_scheduler_boundary, "read_launchd_job_print", return_value=completed):
            result = fleet.launchd_health_inspect_job("fixture", plist, FIXTURE_UID, time.time(),
                                                       FIXTURE_SPAWN_TIMEOUT_SECONDS)
        assert result["status"] == expected, result
    assert "last exit 1" in result["detail"], result


def test_launchd_zero_exit_without_independent_marker_is_unknown():
    plist = {"ProgramArguments": [sys.executable], "StartInterval": FIXTURE_INTERVAL_SECONDS}
    for label in (schedule.LABEL, fleet.LEAK_CACHE_REFRESH_LAUNCHD_LABEL):
        with mock.patch.object(fleet, "launchd_health_exit_and_pid", return_value=(0, None, None)):
            result = fleet.launchd_health_inspect_job(label, plist, FIXTURE_UID, time.time(),
                                                       FIXTURE_SPAWN_TIMEOUT_SECONDS)
        assert result["status"] == "UNKNOWN" and "last exit 0" in result["detail"], result


def test_launchd_unavailable_inventory_preserves_retention_health():
    from spendguard.platform import full_snapshot_retention

    warning = {"label": "fixture-retention", "status": "RED", "detail": "deferred"}
    with tempfile.TemporaryDirectory() as temporary:
        root = pathlib.Path(temporary)
        with mock.patch.object(full_snapshot_retention, "snapshot_retention_deferral_health", return_value=warning):
            missing = launchd_host_health(agents_dir=root / "missing", uid=FIXTURE_UID)
            with mock.patch.object(pathlib.Path, "glob", side_effect=OSError("fixture unavailable")):
                inaccessible = launchd_host_health(agents_dir=root, uid=FIXTURE_UID)
    for report in (missing, inaccessible):
        assert warning in report["jobs"] and report["status"] == "RED", report


def test_launchd_periodic_run_becomes_observed():
    with tempfile.TemporaryDirectory() as temporary:
        now = time.time()
        plist = {"ProgramArguments": [sys.executable], "StartInterval": FIXTURE_INTERVAL_SECONDS}
        with mock.patch.object(fleet.config, "HOME", pathlib.Path(temporary)):
            for runs in (1, 2):
                output = f"runs = {runs}\nlast exit code = 0\n"
                completed = subprocess.CompletedProcess([], 0, output, "")
                with mock.patch.object(host_scheduler_boundary, "read_launchd_job_print", return_value=completed):
                    result = fleet.launchd_health_inspect_job("periodic-observed", plist, FIXTURE_UID,
                                                              now + runs, FIXTURE_SPAWN_TIMEOUT_SECONDS)
        assert result["status"] == "OBSERVED", result


def test_launchd_observed_restarts_and_overdue_runs():
    with tempfile.TemporaryDirectory() as temporary:
        root = pathlib.Path(temporary)
        now = time.time()
        def inspect(label, plist, runs, pid, when):
            output = f"runs = {runs}\nlast exit code = 0\n"
            if pid is not None:
                output += f"pid = {pid}\n"
            completed = subprocess.CompletedProcess([], 0, output, "")
            with mock.patch.object(host_scheduler_boundary, "read_launchd_job_print", return_value=completed):
                return fleet.launchd_health_inspect_job(label, plist, FIXTURE_UID, when,
                                                        FIXTURE_SPAWN_TIMEOUT_SECONDS)
        with mock.patch.object(fleet.config, "HOME", root):
            daemon = {"ProgramArguments": [sys.executable], "KeepAlive": True}
            assert inspect("daemon", daemon, 1, 101, now)["status"] == "UNKNOWN"
            assert inspect("daemon", daemon, 4, 104, now + FIXTURE_INTERVAL_SECONDS)["status"] == "RED"
            periodic = {"ProgramArguments": [sys.executable], "StartInterval": FIXTURE_INTERVAL_SECONDS}
            assert inspect("periodic", periodic, 1, None, now)["status"] == "UNKNOWN"
            assert inspect("periodic", periodic, 1, None, now + FIXTURE_INTERVAL_SECONDS * 3)["status"] == "RED"
            assert inspect("hung", periodic, 2, 105, now)["status"] == "UNKNOWN"
            assert inspect("hung", periodic, 2, 105, now + FIXTURE_INTERVAL_SECONDS * 3)["status"] == "RED"


def test_launchd_sparse_restart_churn_is_red():
    with tempfile.TemporaryDirectory() as temporary:
        now = time.time()
        plist = {"ProgramArguments": [sys.executable], "KeepAlive": True}
        with mock.patch.object(fleet.config, "HOME", pathlib.Path(temporary)):
            for runs, when in ((1, now), (7, now + 600)):
                output = f"pid = {runs + 100}\nruns = {runs}\nlast exit code = 0\n"
                completed = subprocess.CompletedProcess([], 0, output, "")
                with mock.patch.object(host_scheduler_boundary, "read_launchd_job_print", return_value=completed):
                    result = fleet.launchd_health_inspect_job("sparse-daemon", plist, FIXTURE_UID, when,
                                                              FIXTURE_SPAWN_TIMEOUT_SECONDS)
            assert result["status"] == "RED", result


def test_launchd_calendar_zero_exit_becomes_overdue():
    with tempfile.TemporaryDirectory() as temporary:
        now = time.time()
        plist = {"ProgramArguments": [sys.executable], "StartCalendarInterval": {"Hour": 3, "Minute": 0}}
        output = "runs = 1\nlast exit code = 0\n"
        completed = subprocess.CompletedProcess([], 0, output, "")
        with mock.patch.object(fleet.config, "HOME", pathlib.Path(temporary)):
            with mock.patch.object(host_scheduler_boundary, "read_launchd_job_print", return_value=completed):
                fleet.launchd_health_inspect_job("calendar", plist, FIXTURE_UID, now, FIXTURE_SPAWN_TIMEOUT_SECONDS)
                result = fleet.launchd_health_inspect_job("calendar", plist, FIXTURE_UID, now + 3 * 24 * 60 * 60,
                                                          FIXTURE_SPAWN_TIMEOUT_SECONDS)
            assert result["status"] == "RED", result


def test_launchd_sparse_periodic_activity_is_not_assumed_recent():
    with tempfile.TemporaryDirectory() as temporary:
        now = time.time()
        plist = {"ProgramArguments": [sys.executable], "StartInterval": FIXTURE_INTERVAL_SECONDS}
        with mock.patch.object(fleet.config, "HOME", pathlib.Path(temporary)):
            for runs, when in ((1, now), (2, now + 3 * FIXTURE_INTERVAL_SECONDS),
                               (2, now + 3 * FIXTURE_INTERVAL_SECONDS + 1)):
                completed = subprocess.CompletedProcess([], 0, f"runs = {runs}\nlast exit code = 0\n", "")
                with mock.patch.object(host_scheduler_boundary, "read_launchd_job_print", return_value=completed):
                    result = fleet.launchd_health_inspect_job("sparse-periodic", plist, FIXTURE_UID, when,
                                                              FIXTURE_SPAWN_TIMEOUT_SECONDS)
                if runs > 1:
                    assert result["status"] == "UNKNOWN", result


def test_launchd_unsupported_calendar_and_shared_log_are_unknown():
    with tempfile.TemporaryDirectory() as temporary:
        now = time.time()
        with mock.patch.object(fleet.config, "HOME", pathlib.Path(temporary)):
            for calendar_schedule in ({"Weekday": 1, "Hour": 3}, [{"Hour": 3}, {"Hour": 4}]):
                plist = {"ProgramArguments": [sys.executable], "StartCalendarInterval": calendar_schedule}
                for runs in (1, 2):
                    completed = subprocess.CompletedProcess([], 0, f"runs = {runs}\nlast exit code = 0\n", "")
                    with mock.patch.object(host_scheduler_boundary, "read_launchd_job_print", return_value=completed):
                        result = fleet.launchd_health_inspect_job(str(schedule), plist, FIXTURE_UID, now + runs,
                                                                  FIXTURE_SPAWN_TIMEOUT_SECONDS)
                assert result["status"] == "UNKNOWN", result
            plist = {"ProgramArguments": [sys.executable], "StartInterval": FIXTURE_INTERVAL_SECONDS}
            completed = subprocess.CompletedProcess([], 0, "runs = 1\nlast exit code = 0\n", "")
            with mock.patch.object(host_scheduler_boundary, "read_launchd_job_print", return_value=completed):
                with mock.patch.object(fleet, "launchd_health_freshness_evidence", return_value=(now, None)):
                    result = fleet.launchd_health_inspect_job("shared-log", plist, FIXTURE_UID, now,
                                                              FIXTURE_SPAWN_TIMEOUT_SECONDS)
            assert result["status"] == "UNKNOWN", result


if __name__ == "__main__":
    exercise_launchd_health_read_boundary()
    exercise_launchd_host_health_inventory()
    test_tripwire_launchd_exit_meanings()
    test_missing_declared_refresh_is_red()
    test_launchd_generic_failure_reports_declared_log_and_check_command()
    test_launchd_receipt_inventory_works_without_checkout_scripts()
    test_launchd_receipt_separates_statuses_and_reasons()
    test_launchd_live_keepalive_and_prior_failure()
    test_launchd_zero_exit_without_independent_marker_is_unknown()
    test_launchd_unavailable_inventory_preserves_retention_health()
    test_launchd_periodic_run_becomes_observed()
    test_launchd_observed_restarts_and_overdue_runs()
    test_launchd_sparse_restart_churn_is_red()
    test_launchd_calendar_zero_exit_becomes_overdue()
    test_launchd_sparse_periodic_activity_is_not_assumed_recent()
    test_launchd_unsupported_calendar_and_shared_log_are_unknown()
    print("launchd host health inventory: PASS")
