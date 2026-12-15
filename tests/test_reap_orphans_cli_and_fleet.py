"""Offline guards for the operator orphan-reaper surface and its periodic fleet registration."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reap-orphans-cli-and-fleet-")
import contextlib
import io
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-reap-cli-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from spendguard import cli, fleet, warm_stdio_daemon

TEST_LANE_LABEL = "codex"
TEST_DEAD_OWNER_PID = 8201
TEST_LIVE_OWNER_PID = 8202
TEST_ORPHAN_SERVER_PID = 7201
TEST_LIVE_SERVER_PID = 7202
TEST_UNREADABLE_PROCESS_PID = 7203
TEST_REAP_ERROR = "reap(7201): group still alive after SIGKILL grace"
TEST_CROSS_UID_SKIPPED = 245


def _operator_reap_report(*, execute, error=False):
    return {"scanned": 2, "orphans": [TEST_ORPHAN_SERVER_PID],
            "reaped": [TEST_ORPHAN_SERVER_PID] if execute and not error else [],
            "cross_uid_skipped": TEST_CROSS_UID_SKIPPED,
            "unreadable": [f"{TEST_UNREADABLE_PROCESS_PID}: RuntimeError"],
            "errors": [TEST_REAP_ERROR] if error else [],
            "marked": [
                {"pid": TEST_ORPHAN_SERVER_PID, "lane": TEST_LANE_LABEL,
                 "owner_pid": TEST_DEAD_OWNER_PID, "owner_state": "dead", "orphan": True},
                {"pid": TEST_LIVE_SERVER_PID, "lane": TEST_LANE_LABEL,
                 "owner_pid": TEST_LIVE_OWNER_PID, "owner_state": "alive", "orphan": False},
            ]}


def _invoke_reap_orphans_cli(arguments, report):
    original_reaper = warm_stdio_daemon.reap_orphaned_warm_servers
    calls = []

    def recorded_reaper(lane=None, execute=True):
        calls.append((lane, execute))
        return report

    warm_stdio_daemon.reap_orphaned_warm_servers = recorded_reaper
    output = io.StringIO()
    try:
        with contextlib.redirect_stdout(output):
            return_code = cli.reap_orphaned_warm_servers_cli(arguments)
    finally:
        warm_stdio_daemon.reap_orphaned_warm_servers = original_reaper
    return return_code, output.getvalue(), calls


def test_reap_orphans_cli_dry_run_is_default_and_surfaces_owner_counts_and_unreadable():
    return_code, output, calls = _invoke_reap_orphans_cli([], _operator_reap_report(execute=False))
    assert return_code == 0
    assert calls == [(None, False)]
    assert "2 marked server(s), 1 provably-dead orphan(s)" in output
    assert f"owner {TEST_LIVE_OWNER_PID}: alive" in output
    assert f"unreadable: {TEST_UNREADABLE_PROCESS_PID}: RuntimeError" in output
    assert f"{TEST_CROSS_UID_SKIPPED} cross-uid processes skipped" in output
    assert "would reap: 1" in output


def test_reap_orphans_cli_execute_json_passes_lane_and_emits_valid_machine_report():
    report = _operator_reap_report(execute=True)
    return_code, output, calls = _invoke_reap_orphans_cli(
        ["--execute", "--lane", TEST_LANE_LABEL, "--json"], report)
    payload = json.loads(output)
    assert return_code == 0
    assert calls == [(TEST_LANE_LABEL, True)]
    assert payload["mode"] == "execute"
    assert payload["reaped"] == [TEST_ORPHAN_SERVER_PID]
    assert payload["unreadable"]
    assert payload["cross_uid_skipped"] == TEST_CROSS_UID_SKIPPED


def test_reap_orphans_cli_caps_genuine_unreadable_sample_but_preserves_counts():
    report = _operator_reap_report(execute=False)
    report["unreadable"] = [f"{TEST_UNREADABLE_PROCESS_PID + offset}: RuntimeError"
                            for offset in range(cli.REAP_UNREADABLE_SAMPLE_MAX + 3)]
    return_code, output, _ = _invoke_reap_orphans_cli(["--json"], report)
    payload = json.loads(output)
    assert return_code == 0
    assert len(payload["unreadable"]) == cli.REAP_UNREADABLE_SAMPLE_MAX
    assert payload["unreadable_count"] == cli.REAP_UNREADABLE_SAMPLE_MAX + 3
    assert payload["unreadable_truncated"] is True
    assert payload["cross_uid_skipped"] == TEST_CROSS_UID_SKIPPED


def test_reap_orphans_cli_exit_one_only_for_reap_errors():
    return_code, output, _ = _invoke_reap_orphans_cli(["--execute"], _operator_reap_report(execute=True, error=True))
    assert return_code == 1
    assert TEST_REAP_ERROR in output


def test_periodic_fleet_registry_contains_orphan_reaper_job():
    jobs = fleet.periodic_launchd_job_registry()
    matches = [job for job in jobs if job["Label"] == fleet.ORPHAN_REAP_LAUNCHD_LABEL]
    assert len(matches) == 1
    job = matches[0]
    assert job["StartInterval"] == fleet.ORPHAN_REAP_LAUNCHD_INTERVAL_S
    assert all(argument in job["ProgramArguments"] for argument in fleet.ORPHAN_REAP_LAUNCHD_COMMAND_ARGUMENTS)
    assert fleet.ORPHAN_REAP_BOUNDED_LOG_FLAG in job["ProgramArguments"]
    assert str(fleet.config.HOME / fleet.ORPHAN_REAP_LOG_BASENAME) in job["ProgramArguments"]
    assert job["StandardOutPath"] == job["StandardErrorPath"]
    assert job["StandardOutPath"] == os.devnull


def test_periodic_fleet_registry_contains_lane_leak_tripwire_job():
    jobs = fleet.periodic_launchd_job_registry()
    matches = [job for job in jobs if job["Label"] == fleet.LANE_LEAK_TRIPWIRE_LAUNCHD_LABEL]
    assert len(matches) == 1
    job = matches[0]
    assert job["StartInterval"] == fleet.LANE_LEAK_TRIPWIRE_LAUNCHD_INTERVAL_S
    assert all(argument in job["ProgramArguments"] for argument in fleet.LANE_LEAK_TRIPWIRE_LAUNCHD_COMMAND_ARGUMENTS)
    assert fleet.LANE_LEAK_TRIPWIRE_BOUNDED_LOG_FLAG in job["ProgramArguments"]
    assert str(fleet.config.HOME / fleet.LANE_LEAK_TRIPWIRE_LOG_BASENAME) in job["ProgramArguments"]
    install_name = job["Label"] + fleet.FLEET_LAUNCHD_PLIST_SUFFIX
    assert install_name == fleet.LANE_LEAK_TRIPWIRE_LAUNCHD_LABEL + fleet.FLEET_LAUNCHD_PLIST_SUFFIX
    assert job["RunAtLoad"] is True
    assert job["StandardOutPath"] == job["StandardErrorPath"] == os.devnull


def test_bounded_fleet_log_rotates_one_generation_and_caps_live_file():
    with tempfile.TemporaryDirectory() as directory:
        log_path = os.path.join(directory, fleet.ORPHAN_REAP_LOG_BASENAME)
        record = "x" * 12
        cap = 20
        fleet.append_bounded_fleet_log_record(log_path, record, max_bytes=cap, keep=fleet.FLEET_LOG_KEEP)
        fleet.append_bounded_fleet_log_record(log_path, record, max_bytes=cap, keep=fleet.FLEET_LOG_KEEP)
        assert os.path.getsize(log_path) <= cap
        assert os.path.exists(f"{log_path}.1")
        assert not os.path.exists(f"{log_path}.{fleet.FLEET_LOG_KEEP + 1}")


FLEET_CAPTURE_MODULE = "spendguard.platform.fleet_job_failure_capture"
FIXTURE_JOB_LABEL = "fixture.failure.capture"
FIXTURE_TARGET_MODULE = "fixture_fleet_failure_target"
FIXTURE_FAILURE_MESSAGE = "fixture import failure"


def test_periodic_fleet_jobs_declare_logs_and_use_capture_launcher():
    for job in fleet.periodic_launchd_job_registry():
        assert job["LogPath"], f"{job['Label']} has no LogPath"
        assert job["ProgramArguments"][:3] == [sys.executable, "-P", str(pathlib.Path(fleet.fleet_job_failure_capture.__file__).resolve())], job
        assert job["LogPath"] in job["ProgramArguments"], job


def test_refresh_declares_log_beneath_configured_home():
    job = next(job for job in fleet.periodic_launchd_job_registry()
               if job["Label"] == fleet.LEAK_CACHE_REFRESH_LAUNCHD_LABEL)
    assert job["LogPath"], "refresh has no LogPath"
    assert pathlib.Path(job["LogPath"]).parent == fleet.config.HOME
    assert job["CheckCommand"], "refresh has no CheckCommand"


def _run_fleet_failure_capture(root, target, *, isolated=False, mode="module"):
    log_path = root / "failure.log"
    env = os.environ.copy()
    env["SPENDGUARD_HOME"] = str(root / "home")
    if isolated:
        launcher = pathlib.Path(fleet.__file__).parent / "fleet_job_failure_capture.py"
        command = [sys.executable, "-I", str(launcher)]
    else:
        env["PYTHONPATH"] = os.pathsep.join((str(root), env.get("PYTHONPATH", "")))
        command = [sys.executable, "-P", str(pathlib.Path(fleet.fleet_job_failure_capture.__file__).resolve())]
    result = subprocess.run([*command, FIXTURE_JOB_LABEL, str(log_path), mode, target],
                            env=env, capture_output=True, text=True, cwd=root)
    return result, log_path


def test_fleet_capture_records_import_failure_without_spendguard_importable():
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        result, log_path = _run_fleet_failure_capture(root, FIXTURE_TARGET_MODULE, isolated=True)
        assert log_path.exists(), "import failure did not produce a log"
        assert result.returncode == 1, result.stderr
        detail = log_path.read_text()
        assert "Traceback" in detail and "ImportError" in detail and FIXTURE_TARGET_MODULE in detail
        assert FIXTURE_JOB_LABEL in detail and sys.executable in detail


def test_fleet_capture_records_target_import_traceback():
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        (root / (FIXTURE_TARGET_MODULE + ".py")).write_text(f"raise RuntimeError({FIXTURE_FAILURE_MESSAGE!r})\n")
        result, log_path = _run_fleet_failure_capture(root, FIXTURE_TARGET_MODULE)
        assert log_path.exists(), "target import failure did not produce a log"
        assert result.returncode == 1, result.stderr
        assert FIXTURE_FAILURE_MESSAGE in log_path.read_text() and "Traceback" in log_path.read_text()


def test_fleet_capture_records_broken_parent_package_import():
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        package = root / "spendguard"
        shutil.copytree(pathlib.Path(fleet.__file__).resolve().parent.parent, package)
        (package / "__init__.py").write_text(f"raise RuntimeError({FIXTURE_FAILURE_MESSAGE!r})\n")
        # A venv startup hook may have already cached spendguard before the launcher starts.
        (root / (FIXTURE_TARGET_MODULE + ".py")).write_text(
            "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parent))\n"
            "sys.modules.pop('spendguard', None)\nimport spendguard\nraise RuntimeError('target failure')\n")
        result, log_path = _run_fleet_failure_capture(root, FIXTURE_TARGET_MODULE)
        assert log_path.exists(), "parent package failure did not produce a log"
        assert result.returncode == 1, result.stderr
        assert FIXTURE_FAILURE_MESSAGE in log_path.read_text() and "Traceback" in log_path.read_text()


def test_fleet_capture_bounds_oversized_failure_record():
    from spendguard.platform.fleet_job_failure_capture import (
        FLEET_JOB_FAILURE_LOG_BACKUPS, FLEET_JOB_FAILURE_LOG_MAX_BYTES,
        FLEET_JOB_FAILURE_RECORD_MAX_BYTES, FLEET_JOB_FAILURE_RECORD_HEAD_BYTES,
        FLEET_JOB_FAILURE_RECORD_TAIL_BYTES, bound_fleet_job_failure_record,
    )
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        message = "x" * (FLEET_JOB_FAILURE_RECORD_MAX_BYTES * 3)
        (root / (FIXTURE_TARGET_MODULE + ".py")).write_text(
            f"try:\n    raise ValueError({message!r})\nexcept ValueError:\n    raise RuntimeError({FIXTURE_FAILURE_MESSAGE!r})\n")
        result, log_path = _run_fleet_failure_capture(root, FIXTURE_TARGET_MODULE)
        assert result.returncode == 1, result.stderr
        data = log_path.read_bytes()
        assert len(data) <= FLEET_JOB_FAILURE_RECORD_MAX_BYTES
        assert sum(path.stat().st_size for path in root.glob("failure.log*")) <= FLEET_JOB_FAILURE_LOG_MAX_BYTES * (FLEET_JOB_FAILURE_LOG_BACKUPS + 1) + FLEET_JOB_FAILURE_RECORD_MAX_BYTES
        assert data.rstrip().endswith(f"RuntimeError: {FIXTURE_FAILURE_MESSAGE}".encode())
        marker_start = data.index(b"[... ")
        marker_end = data.index(b" bytes elided ...]", marker_start)
        elided = int(data[marker_start + len(b"[... "):marker_end])
        assert elided > 0
        bounded_sample = bound_fleet_job_failure_record(message)
        expected_elided = len(message.encode()) - FLEET_JOB_FAILURE_RECORD_HEAD_BYTES - FLEET_JOB_FAILURE_RECORD_TAIL_BYTES
        assert f"[... {expected_elided} bytes elided ...]" in bounded_sample
        assert len(data[:marker_start]) - 1 == FLEET_JOB_FAILURE_RECORD_HEAD_BYTES
        assert len(data[marker_end + len(b" bytes elided ...]\n"):-1]) == FLEET_JOB_FAILURE_RECORD_TAIL_BYTES


def test_fleet_capture_preserves_system_exit_code():
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        (root / (FIXTURE_TARGET_MODULE + ".py")).write_text("raise SystemExit(3)\n")
        result, _ = _run_fleet_failure_capture(root, FIXTURE_TARGET_MODULE)
        assert result.returncode == 3, result.stderr


def test_fleet_capture_clean_module_exit_has_no_record():
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        (root / (FIXTURE_TARGET_MODULE + ".py")).write_text("import sys\nsys.exit(0)\n")
        result, log_path = _run_fleet_failure_capture(root, FIXTURE_TARGET_MODULE)
        assert result.returncode == 0, result.stderr
        assert not log_path.exists() or not log_path.read_text(), "clean exit produced a failure record"


def test_fleet_capture_nonzero_module_exit_has_short_record():
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        (root / (FIXTURE_TARGET_MODULE + ".py")).write_text("import sys\nsys.exit(3)\n")
        result, log_path = _run_fleet_failure_capture(root, FIXTURE_TARGET_MODULE)
        assert result.returncode == 3, result.stderr
        detail = log_path.read_text()
        assert "exited with code 3" in detail, detail
        assert len(detail.splitlines()) == 1 and "Traceback" not in detail, detail
        assert FIXTURE_JOB_LABEL in detail and sys.executable in detail


def test_fleet_capture_callable_return_is_ignored():
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        (root / (FIXTURE_TARGET_MODULE + ".py")).write_text("def fixture_entry():\n    return {'result': 'value'}\n")
        result, log_path = _run_fleet_failure_capture(root, FIXTURE_TARGET_MODULE + ":fixture_entry", mode="callable")
        assert result.returncode == 0, result.stderr
        assert not log_path.exists() or not log_path.read_text(), "callable return produced a failure record"


def test_fleet_capture_rotates_bounded_failure_log():
    assert importlib.util.find_spec(FLEET_CAPTURE_MODULE), "failure capture launcher is missing"
    from spendguard.platform.fleet_job_failure_capture import FLEET_JOB_FAILURE_LOG_MAX_BYTES
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        (root / (FIXTURE_TARGET_MODULE + ".py")).write_text(f"raise RuntimeError({FIXTURE_FAILURE_MESSAGE!r})\n")
        (root / "failure.log").write_text("x" * FLEET_JOB_FAILURE_LOG_MAX_BYTES)
        for _ in range(3):
            result, log_path = _run_fleet_failure_capture(root, FIXTURE_TARGET_MODULE)
            assert result.returncode == 1, result.stderr
            assert log_path.stat().st_size <= FLEET_JOB_FAILURE_LOG_MAX_BYTES
        assert pathlib.Path(str(log_path) + ".1").exists(), "failure log did not rotate"


if __name__ == "__main__":
    cases = [fn for name, fn in sorted(globals().items()) if name.startswith("test_") and callable(fn)]
    for case in cases:
        case()
        print(f"  [OK] {case.__name__}")
    print(f"\nOK test_reap_orphans_cli_and_fleet: {len(cases)} test(s) passed")
