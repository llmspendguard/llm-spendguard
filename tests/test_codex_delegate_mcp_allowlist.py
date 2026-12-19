
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-delegate-mcp-allowlist-")
import json
import subprocess

from spendguard.generate.execution import codex_exec


def test_codex_relative_worker_home_uses_spendguard_home(tmp_path, monkeypatch):
    from spendguard import config
    source = tmp_path / "source"
    source.mkdir()
    (source / codex_exec.CODEX_POOL_AUTH_FILENAME).write_text("{}", encoding="utf-8")
    (source / codex_exec.CODEX_POOL_CONFIG_FILENAME).write_text("", encoding="utf-8")
    home = tmp_path / "spendguard"
    monkeypatch.setattr(config, "HOME", home)
    monkeypatch.setattr(config, "codex_daemon_pool_settings", lambda: {"isolate_homes": True})
    monkeypatch.setattr(codex_exec, "_codex_home", lambda: str(source))
    monkeypatch.setenv("SPENDGUARD_CODEX_DAEMON_POOL_HOME_ROOT", "relative-workers")
    assert codex_exec.codex_daemon_worker_home(0).parent == (home / "relative-workers").resolve()


def test_codex_delegate_mcp_override_keeps_transport(tmp_path, monkeypatch):
    (tmp_path / codex_exec.CODEX_CONFIG_FILENAME).write_text(
        '[mcp_servers.example]\ncommand = "example-command"\n'
        '[mcp_servers.allowed]\nurl = "https://example.invalid"\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    from spendguard import config
    monkeypatch.setattr(config, "_cfg_get", lambda *args: ["allowed"])
    assert codex_exec._mcp_disable_flags() == [
        "-c", 'mcp_servers.example={command="example-command",enabled=false}']


def test_codex_delegate_discovers_plugin_stdio_and_keeps_http(tmp_path, monkeypatch):
    (tmp_path / codex_exec.CODEX_CONFIG_FILENAME).write_text(
        '[mcp_servers.configured]\ncommand = "config-command"\n'
        '[mcp_servers.remote]\nurl = "https://example.invalid"\n'
        '[plugins."sample@market"]\nenabled = true\n', encoding="utf-8")
    plugin = tmp_path / "plugins" / "cache" / "market" / "sample" / "version"
    plugin.mkdir(parents=True)
    (plugin / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "plugin_server": {"command": "plugin-command"}}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    from spendguard import config
    monkeypatch.setattr(config, "_cfg_get", lambda *args: [])
    flags = codex_exec._mcp_disable_flags()
    assert flags == ["-c", 'mcp_servers.configured={command="config-command",enabled=false}',
                     "-c", 'mcp_servers.plugin_server={command="plugin-command",enabled=false}']
    executable = codex_exec._bin()
    if executable:
        result = subprocess.run([executable, "mcp", "list", "--json", *flags],
                                capture_output=True, text=True, check=True)
        servers = {server["name"]: server for server in json.loads(result.stdout)}
        assert not servers["configured"]["enabled"]
        assert not servers["plugin_server"]["enabled"]
        assert servers["remote"]["enabled"]


def test_pool_worker_disables_all_mcp_including_allowed_http(tmp_path, monkeypatch):
    from spendguard import config, codex_daemon
    (tmp_path / codex_exec.CODEX_CONFIG_FILENAME).write_text(
        '[mcp_servers.local]\ncommand = "fixture-command"\n'
        '[mcp_servers.remote]\nurl = "https://example.invalid"\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(config, "_cfg_get", lambda *args: ["local", "remote"])
    monkeypatch.setattr(codex_exec, "_bin", lambda: "fixture-codex")
    worker = codex_daemon._CodexDaemon()
    worker._pool_worker = True
    command = worker._spawn_cmd()
    assert 'mcp_servers.local={command="fixture-command",enabled=false}' in command
    assert 'mcp_servers.remote={url="https://example.invalid",enabled=false}' in command
    assert codex_exec._mcp_disable_flags() == []


def test_installed_codex_accepts_disabled_server_override(tmp_path, monkeypatch):
    executable = codex_exec._bin()
    if not executable:
        import pytest
        pytest.skip("codex CLI unavailable")
    (tmp_path / codex_exec.CODEX_CONFIG_FILENAME).write_text(
        '[mcp_servers.example]\ncommand = "example-command"\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    from spendguard import config
    monkeypatch.setattr(config, "_cfg_get", lambda *args: [])
    result = subprocess.run([executable, "mcp", "list", "--json", *codex_exec._mcp_disable_flags()],
                            capture_output=True, text=True, check=True)
    assert not next(server for server in json.loads(result.stdout) if server["name"] == "example")["enabled"]


def run_codex_delegate_mcp_allowlist_cases():
    import tempfile
    from pathlib import Path
    from pytest import MonkeyPatch, skip

    with tempfile.TemporaryDirectory() as directory, MonkeyPatch.context() as monkeypatch:
        test_codex_relative_worker_home_uses_spendguard_home(Path(directory), monkeypatch)
    print("PASS: test_codex_relative_worker_home_uses_spendguard_home")
    with tempfile.TemporaryDirectory() as directory, MonkeyPatch.context() as monkeypatch:
        test_codex_delegate_mcp_override_keeps_transport(Path(directory), monkeypatch)
    print("PASS: test_codex_delegate_mcp_override_keeps_transport")
    with tempfile.TemporaryDirectory() as directory, MonkeyPatch.context() as monkeypatch:
        test_codex_delegate_discovers_plugin_stdio_and_keeps_http(Path(directory), monkeypatch)
    print("PASS: test_codex_delegate_discovers_plugin_stdio_and_keeps_http")
    with tempfile.TemporaryDirectory() as directory, MonkeyPatch.context() as monkeypatch:
        test_pool_worker_disables_all_mcp_including_allowed_http(Path(directory), monkeypatch)
    print("PASS: test_pool_worker_disables_all_mcp_including_allowed_http")
    with tempfile.TemporaryDirectory() as directory, MonkeyPatch.context() as monkeypatch:
        try:
            test_installed_codex_accepts_disabled_server_override(Path(directory), monkeypatch)
        except skip.Exception as exc:
            print(f"SKIP: test_installed_codex_accepts_disabled_server_override: {exc}")
        else:
            print("PASS: test_installed_codex_accepts_disabled_server_override")


if __name__ == "__main__":
    run_codex_delegate_mcp_allowlist_cases()
