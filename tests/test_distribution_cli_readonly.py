"""Exercise read-only commands against a populated registry through the CLI."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-cli-readonly-")
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sysconfig
import tempfile
import venv

CLI_READONLY_REPOSITORY = Path(__file__).resolve().parents[1]
CLI_READONLY_SOURCE = Path(os.environ.get("CLI_READONLY_SOURCE", CLI_READONLY_REPOSITORY / "src"))
CLI_READONLY_COMMANDS = (("distribute", "--dry-run", "--json"), ("doctor",),
                         ("distribute", "--check", "--json"))
CLI_READONLY_TRACE_HOOK = '''import os, sys
if sys.argv[0] == "-c":
    with open(os.environ["CLI_READONLY_PROBE_TRACE"], "a") as probe_trace:
        probe_trace.write("probe\\n")
    import spendguard
    spendguard.install()

def trace_registry_entry(frame, event, arg):
    if event == "call" and frame.f_code.co_name == "registered_interpreters" and frame.f_globals.get("__name__") == "spendguard.platform.fleet":
        names = []
        caller = frame.f_back
        while caller:
            names.append(caller.f_code.co_name)
            caller = caller.f_back
        with open(os.environ["CLI_READONLY_TRACE"], "a") as trace:
            trace.write(",".join(names) + "\\n")
        if os.environ.get("CLI_READONLY_EXPECTED") in names:
            sys.setprofile(None)
sys.setprofile(trace_registry_entry)
'''


def snapshot_cli_registry_rows(registry):
    with sqlite3.connect(f"file:{registry}?mode=ro", uri=True) as connection:
        return "\n".join(connection.iterdump()).encode()


def exercise_distribution_cli_state_snapshot():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home = root / "home"
        home.mkdir()
        interpreter = root / "interpreter"
        venv.EnvBuilder(with_pip=False).create(interpreter)
        site = next(interpreter.glob("lib/python*/site-packages"))
        (site / "fixture-dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n")
        (site / "sitecustomize.py").write_text(CLI_READONLY_TRACE_HOOK)
        python = interpreter / "bin" / "python"
        state = home / "state"
        state.mkdir()
        trace = root / "registry-trace"
        environment = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(state),
                           PYTHONPATH=str(CLI_READONLY_SOURCE), PYTHONDONTWRITEBYTECODE="1",
                           SPENDGUARD_NO_AUTOINSTALL="1", SPENDGUARD_TEST_ISOLATED="1",
                           SPENDGUARD_TEST_CLI_OFFLINE="1", CLI_READONLY_TRACE=str(trace),
                           CLI_READONLY_PROBE_TRACE=str(root / "probe-trace"))
        initialize = subprocess.run(
            [str(python), "-B", "-c", "from spendguard.platform import fleet; fleet._fleet_db().close()"],
            env=environment, capture_output=True, text=True, check=False)
        assert initialize.returncode == 0, initialize.stderr
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=CLI_READONLY_REPOSITORY, text=True).strip()
        (state / "current_release.json").write_text(json.dumps({"sha": commit}))
        registry = state / "fleet.db"
        missing_root = home / "removed-venv"
        with sqlite3.connect(registry) as connection:
            # Startup may already have registered this interpreter; exercise that case.
            connection.execute(
                "INSERT OR IGNORE INTO registered_interpreters(python_executable,venv_root,first_seen,last_seen) VALUES(?,?,?,?)",
                (str(python), str(interpreter), "startup", "startup"))
            connection.executemany(
                "INSERT OR REPLACE INTO registered_interpreters(python_executable,venv_root,first_seen,last_seen) VALUES(?,?,?,?)",
                [(str(python), str(interpreter), "fixture", "fixture"),
                 (str(missing_root / "bin" / "python"), str(missing_root), "fixture", "fixture")])
        with sqlite3.connect(registry) as connection:
            connection.execute("UPDATE registered_interpreters SET venv_device=?, venv_fsid=? WHERE venv_root=?",
                               (home.stat().st_dev, str(os.statvfs(home).f_fsid), str(missing_root)))
        with sqlite3.connect(registry) as connection:
            connection.execute("INSERT INTO consumers(pid,venv_root,python_executable) VALUES(?,?,?)",
                               (os.getppid(), str(interpreter / "other-identity"), str(python)))
        with sqlite3.connect(registry) as connection:
            connection.execute("DROP TABLE fleet_retirement_audit")
        assert python.is_file() and missing_root.parent.is_dir() and not missing_root.exists()
        before = snapshot_cli_registry_rows(registry)
        for command in CLI_READONLY_COMMANDS:
            (root / "probe-trace").unlink(missing_ok=True)
            trace.unlink(missing_ok=True)
            expected = "reconcile_registered_host_installations" if command == ("doctor",) else "discover_distribution_interpreters"
            environment["CLI_READONLY_EXPECTED"] = expected
            result = subprocess.run([str(python), "-B", "-m", "spendguard", *command], env=environment,
                                    capture_output=True, text=True, check=False)
            assert result.stdout.strip(), (command, result.returncode, result.stderr)
            calls = trace.read_text().splitlines() if trace.exists() else []
            assert any(expected in call.split(",") for call in calls), (command, calls, result.stdout, result.stderr)
            if command == ("doctor",):
                assert (root / "probe-trace").exists(), "doctor did not launch the consumer probe"
            after = snapshot_cli_registry_rows(registry)
            assert after == before, command
            if "--dry-run" in command:
                assert str(missing_root / "bin" / "python") in json.loads(result.stdout)["would_retire"]
            if "--check" in command:
                # --check stays read-only: the dead registration is listed but only a
                # successful apply run prunes it; even the audit table is not recreated.
                with sqlite3.connect(registry) as connection:
                    assert not connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fleet_retirement_audit'").fetchone()
        normal = subprocess.run([str(python), "-B", "-c", "import spendguard; spendguard.install()"],
                                env=environment, capture_output=True, text=True, check=False)
        assert normal.returncode == 0, normal.stderr
        assert snapshot_cli_registry_rows(registry) != after, "normal gate installation did not register"


def test_distribution_check_cli_entry_is_zero_mutation():
    exercise_distribution_cli_state_snapshot()


if __name__ == "__main__":
    test_distribution_check_cli_entry_is_zero_mutation()
    print("PASS dry-run, check and doctor preserve the registry; a successful apply prunes it")
