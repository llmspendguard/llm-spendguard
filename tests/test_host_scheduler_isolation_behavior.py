"""Offline regression for installers sharing a redirected host scheduler boundary."""
import os
import pathlib
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)
os.environ["SPENDGUARD_LAUNCHAGENTS_DIR"] = tempfile.mkdtemp(prefix="sg-launchagents-")
os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"

from spendguard import config, fleet, schedule  # noqa: E402
from spendguard.manage.token_operations import codex_broker_owner as broker  # noqa: E402
from spendguard.platform import mcp_http_launchd as mcp  # noqa: E402
from spendguard.platform import host_scheduler_boundary as host_scheduler  # noqa: E402
import spendguard  # noqa: E402


def exercise_host_scheduler_installer_isolation(monkeypatch, tmp_path, installer_name):
    """A redirected test home writes declarations only in its redirect and never calls launchctl."""
    redirected = tmp_path / "redirected"
    host = tmp_path / "host"
    host.mkdir()
    sentinel = host / "sentinel"
    sentinel.write_bytes(b"unchanged")
    monkeypatch.setenv("SPENDGUARD_LAUNCHAGENTS_DIR", str(redirected))
    monkeypatch.delenv(fleet.FLEET_TEST_ISOLATION_ENV, raising=False)
    monkeypatch.setattr(config, "HOME", tmp_path / "spendguard")
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: host))
    monkeypatch.setattr(fleet.sys, "platform", "darwin")
    monkeypatch.setattr(mcp.fleet, "fleet_control_restarts_enabled", lambda: True)
    monkeypatch.setattr(mcp.distribution_daemon, "inspect_live_mcp_service",
                        lambda settings=None: {"listener_present": False, "package_owned": None})
    monkeypatch.setattr(mcp.distribution_daemon, "distribution_daemon_settings",
                        lambda settings=None: {"mcp_endpoint": "http://localhost:12345/mcp"})
    from spendguard.manage.token_operations import lane_queue
    monkeypatch.setattr(lane_queue, "manage_queue_tick", lambda **kwargs: {})
    calls = []
    authority = host_scheduler.test_host_scheduler_authority()
    def record_subprocess(args, **kwargs):
        calls.append(args)
        source = str(pathlib.Path(spendguard.__file__).resolve().parent)
        return SimpleNamespace(returncode=0, stdout=source, stderr="")
    with patch("subprocess.run", side_effect=record_subprocess):
        installers = {
            "fleet": lambda: fleet.install_periodic_launchd_fleet_jobs(authority=authority),
            "schedule": lambda: schedule.install_schedule(authority=authority),
            "mcp": lambda: mcp.install_mcp_http_launchd_daemon(authority=authority),
            "broker": lambda: broker.install_codex_broker_owner_launchd(
                deployed_python=broker.sys.executable, authority=authority),
        }
        installers[installer_name]()
    assert sentinel.read_bytes() == b"unchanged"
    assert set(host.iterdir()) == {sentinel}
    expected_by_installer = {
        "fleet": {job["Label"] for job in fleet.periodic_launchd_job_registry()},
        "schedule": {schedule.LABEL},
        "mcp": {mcp.MCP_HTTP_LAUNCHD_LABEL},
        "broker": {broker.CODEX_BROKER_OWNER_LAUNCHD_LABEL},
    }
    expected = expected_by_installer[installer_name]
    assert {path.stem for path in redirected.glob("*.plist")} == expected
    assert not any(args[0] == "launchctl" for args in calls)


def exercise_host_scheduler_refusal_isolation(monkeypatch, tmp_path, installer_name):
    """No redirect with a noncanonical configured home must refuse before touching the host directory."""
    host = tmp_path / "host"
    host.mkdir()
    sentinel = host / "sentinel"
    sentinel.write_bytes(b"unchanged")
    authority = host_scheduler.test_host_scheduler_authority()
    monkeypatch.delenv("SPENDGUARD_LAUNCHAGENTS_DIR", raising=False)
    monkeypatch.delenv(fleet.FLEET_TEST_ISOLATION_ENV, raising=False)
    monkeypatch.setattr(config, "HOME", tmp_path / "spendguard")
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: host))
    monkeypatch.setattr(fleet.sys, "platform", "darwin")
    monkeypatch.setattr(mcp.fleet, "fleet_control_restarts_enabled", lambda: True)
    monkeypatch.setattr(mcp.distribution_daemon, "inspect_live_mcp_service",
                        lambda settings=None: {"listener_present": False, "package_owned": None})
    monkeypatch.setattr(mcp.distribution_daemon, "distribution_daemon_settings",
                        lambda settings=None: {"mcp_endpoint": "http://localhost:12345/mcp"})
    calls = []
    def record_subprocess(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    installers = {
        "fleet": lambda: fleet.install_periodic_launchd_fleet_jobs(authority=authority),
        "schedule": lambda: schedule.install_schedule(authority=authority),
        "mcp": lambda: mcp.install_mcp_http_launchd_daemon(authority=authority),
        "broker": lambda: broker.install_codex_broker_owner_launchd(
            deployed_python=broker.sys.executable, authority=authority),
    }
    with patch("subprocess.run", side_effect=record_subprocess):
        try:
            result = installers[installer_name]()
        except RuntimeError as exc:
            assert "refus" in str(exc).lower()
        else:
            assert isinstance(result, dict) and "refus" in str(result).lower(), result
    assert sentinel.read_bytes() == b"unchanged"
    assert set(host.iterdir()) == {sentinel}
    assert not any(args[0] == "launchctl" for args in calls)


def test_host_scheduler_fleet_redirect(monkeypatch, tmp_path):
    exercise_host_scheduler_installer_isolation(monkeypatch, tmp_path, "fleet")


def test_host_scheduler_schedule_redirect(monkeypatch, tmp_path):
    exercise_host_scheduler_installer_isolation(monkeypatch, tmp_path, "schedule")


def test_host_scheduler_mcp_redirect(monkeypatch, tmp_path):
    exercise_host_scheduler_installer_isolation(monkeypatch, tmp_path, "mcp")


def test_host_scheduler_broker_redirect(monkeypatch, tmp_path):
    exercise_host_scheduler_installer_isolation(monkeypatch, tmp_path, "broker")


def test_host_scheduler_fleet_refusal(monkeypatch, tmp_path):
    exercise_host_scheduler_refusal_isolation(monkeypatch, tmp_path, "fleet")


def test_host_scheduler_schedule_refusal(monkeypatch, tmp_path):
    exercise_host_scheduler_refusal_isolation(monkeypatch, tmp_path, "schedule")


def test_host_scheduler_mcp_refusal(monkeypatch, tmp_path):
    exercise_host_scheduler_refusal_isolation(monkeypatch, tmp_path, "mcp")


def test_host_scheduler_broker_refusal(monkeypatch, tmp_path):
    exercise_host_scheduler_refusal_isolation(monkeypatch, tmp_path, "broker")


def test_host_scheduler_mcp_migration_backup_restore(monkeypatch, tmp_path):
    redirected = tmp_path / "redirected"
    redirected.mkdir()
    monkeypatch.setenv(host_scheduler.HOST_SCHEDULER_REDIRECT_ENV, str(redirected))
    authority = host_scheduler.test_host_scheduler_authority()
    foreign = redirected / "foreign.plist"
    original = b"foreign declaration"
    foreign.write_bytes(original)
    monkeypatch.setattr(mcp.distribution_daemon, "inspect_live_mcp_service",
                        lambda settings=None: {"package_owned": False, "label_used": "foreign"})
    monkeypatch.setattr(mcp, "mcp_http_foreign_plist_path", lambda label: foreign)
    monkeypatch.setattr(mcp.distribution_daemon, "distribution_daemon_settings",
                        lambda settings=None: {"mcp_endpoint": "http://localhost:12345/mcp"})
    monkeypatch.setattr(mcp.release, "_git_src", lambda *args: "source-revision")
    monkeypatch.setattr(mcp.fleet, "fleet_control_restarts_enabled", lambda: True)
    monkeypatch.setattr(mcp.fleet, "bootout_declared_launchd_consumer", lambda label: {"ok": True})
    def failed_install(**kwargs):
        foreign.unlink()
        return {"status": "failed", "reason": "simulated replacement failure"}
    monkeypatch.setattr(mcp, "install_mcp_http_launchd_daemon", failed_install)
    def probe(args, **kwargs):
        assert args[0] not in ("launchctl", "crontab")
        return SimpleNamespace(returncode=0, stdout=str(pathlib.Path(spendguard.__file__).resolve().parent), stderr="")
    with patch("subprocess.run", side_effect=probe):
        result = mcp.migrate_mcp_http_to_package_owned(apply=True, authority=authority)
    assert not result["migrated"]
    assert foreign.read_bytes() == original
    backups = list(redirected.glob("foreign.plist.*.bak"))
    assert len(backups) == 1 and backups[0].read_bytes() == original
    assert "refus" in result["reason"].lower()


def test_chunked_child_scheduler_execution_refused(monkeypatch, tmp_path):
    """The suite's constructed child environment blocks real scheduler execution."""
    import importlib.util
    suite_path = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "test" / "chunked_suite.py"
    specification = importlib.util.spec_from_file_location("chunked_suite_isolation_probe", suite_path)
    suite = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(suite)
    child = suite._child_env(str(tmp_path), str(tmp_path), 1)
    monkeypatch.setenv(host_scheduler.HOST_SCHEDULER_REDIRECT_ENV,
                       child[host_scheduler.HOST_SCHEDULER_REDIRECT_ENV])
    with patch("subprocess.run") as run:
        import pytest
        with pytest.raises(host_scheduler.HostSchedulerExecutionRefused, match="redirect is active"):
            host_scheduler.run_host_scheduler_command("launchctl", "list")
        run.assert_not_called()


def test_windows_scheduler_redirect_refuses_host_execution(monkeypatch, tmp_path):
    monkeypatch.setenv(host_scheduler.HOST_SCHEDULER_REDIRECT_ENV, str(tmp_path))
    with patch("subprocess.run") as run:
        import pytest
        with pytest.raises(host_scheduler.HostSchedulerExecutionRefused, match="redirect is active"):
            host_scheduler.run_host_scheduler_command("schtasks", "/delete")
        run.assert_not_called()


def test_mcp_inventory_redirect_names_injection_seam(monkeypatch, tmp_path):
    from spendguard.manage.token_operations.mcp_orphan_inventory import read_mcp_launchd_job_pids
    monkeypatch.setenv(host_scheduler.HOST_SCHEDULER_REDIRECT_ENV, str(tmp_path))
    import pytest
    with pytest.raises(host_scheduler.HostSchedulerExecutionRefused, match="inject protected_reader"):
        read_mcp_launchd_job_pids()


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    raise SystemExit(run_pytest_style(globals()))
