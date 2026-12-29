"""Dead identities are retired durably; living identities remain active."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-fleet-retirement-audit-")
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import time
from unittest.mock import patch

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="fleet-retirement-")
    os.execv(sys.executable, [sys.executable, *sys.argv])

from spendguard import config, fleet

FLEET_LARGE_DEVICE_IDENTITY = 1 << 63
DEAD_PID = 81901
LIVE_PID = 81902
WAL_VANISH_BEFORE_STAT_PID = 81903
WAL_VANISH_BEFORE_READ_PID = 81904
IDENTITY_TIME = "1234"
RETIREMENT_SCALE_COUNT = 400
RETIREMENT_SCALE_SECONDS = 5


def test_fleet_retirement_records_dead_and_preserves_live():
    fleet._fleet_db().close()
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        for pid in (DEAD_PID, LIVE_PID):
            connection.execute("INSERT INTO consumers(pid,pid_create_time) VALUES(?,?)", (pid, IDENTITY_TIME))
    with patch.object(fleet, "_classify_fleet_pid_identity", side_effect=lambda pid, *_: (
        fleet._FLEET_PID_GONE if pid == DEAD_PID else fleet._FLEET_PID_VERIFIED_LIVE
    )):
        rows = fleet.running_consumers(prune=True)
    assert {row["pid"] for row in rows} == {LIVE_PID}
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        audit = connection.execute("SELECT identity,reason FROM fleet_retirement_audit").fetchall()
        assert (str(DEAD_PID), fleet.FLEET_RETIRED_GONE_REASON) in audit
        assert connection.execute("SELECT pid FROM consumers").fetchall() == [(LIVE_PID,)]


def test_missing_registered_interpreter_is_audited():
    missing_root = config.HOME / "removed-environment"
    missing_python = str(missing_root / "bin" / "python")
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        connection.execute(
            "INSERT INTO registered_interpreters(python_executable,venv_root,first_seen,last_seen,venv_device,venv_fsid) VALUES(?,?,?,?,?,?)",
            (missing_python, str(missing_root), IDENTITY_TIME, IDENTITY_TIME, config.HOME.stat().st_dev, str(os.statvfs(config.HOME).f_fsid)),
        )
    assert missing_python in {row["python_executable"] for row in fleet.registered_interpreters()}
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        assert not connection.execute("SELECT 1 FROM fleet_retirement_audit WHERE identity=?", (missing_python,)).fetchone()
    assert missing_python not in {row["python_executable"] for row in fleet.registered_interpreters(retire=True)}
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        assert (missing_python, fleet.FLEET_RETIRED_RECORDED_FS_REASON) in connection.execute(
            "SELECT identity,reason FROM fleet_retirement_audit"
        ).fetchall()


def test_missing_binary_retirement_and_reappearance():
    root = config.HOME / "legacy-environment"
    binary = root / "bin" / "python"
    binary.parent.mkdir(parents=True)
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        connection.execute(
            "INSERT INTO registered_interpreters(python_executable,venv_root,first_seen,last_seen) VALUES(?,?,?,?)",
            (str(binary), str(root), IDENTITY_TIME, IDENTITY_TIME))
    assert fleet._fleet_interpreter_path_is_missing({"python_executable": str(binary), "venv_root": str(root)})
    assert str(binary) not in {row["python_executable"] for row in fleet.registered_interpreters(retire=True)}
    assert root.is_dir()
    binary.touch()
    with patch.object(fleet.sys, "executable", str(binary)), patch.object(fleet.sys, "prefix", str(root)):
        assert fleet.register_enforcing_interpreter()
    assert str(binary) in {row["python_executable"] for row in fleet.registered_interpreters()}


def test_missing_interpreter_requires_mounted_location():
    root = config.HOME / "missing-mount-fixture"
    entry = {"python_executable": str(root / "bin" / "python"), "venv_root": str(root)}
    identity = fleet._fleet_filesystem_identity(config.HOME)
    recorded = dict(entry, venv_device=identity[0], venv_fsid=identity[1])
    assert fleet._fleet_interpreter_path_is_missing(recorded)
    assert not fleet._fleet_interpreter_path_is_missing(dict(recorded, venv_device=identity[0] + 1))
    assert fleet._fleet_interpreter_path_is_missing(entry)
    with patch.object(fleet.pathlib.Path, "stat", side_effect=PermissionError):
        assert not fleet._fleet_interpreter_path_is_missing(entry)


def test_legacy_retirement_trusted_boundary():
    trusted = config.HOME / "trusted-boundary"
    trusted.mkdir()
    nested = trusted / "nested"
    nested.mkdir()
    root = nested / "missing"
    entry = {"python_executable": str(root / "python"), "venv_root": str(root)}
    outside = config.HOME / "external-volume" / "missing"
    outside_entry = {"python_executable": str(outside / "python"), "venv_root": str(outside)}
    with patch.object(fleet.config, "_cfg_get", return_value=[str(trusted)]):
        assert fleet._fleet_interpreter_retirement_reason(entry) == fleet.FLEET_RETIRED_TRUSTED_ROOT_REASON
        assert not fleet._fleet_interpreter_path_is_missing(outside_entry)
        actual_identity = fleet._fleet_filesystem_identity
        with patch.object(fleet, "_fleet_filesystem_identity", side_effect=lambda path: (0, "other") if path == trusted.resolve() else actual_identity(path)):
            assert not fleet._fleet_interpreter_path_is_missing(entry)
        with patch.object(fleet.os.path, "ismount", side_effect=lambda path: path == nested.resolve()):
            assert not fleet._fleet_interpreter_path_is_missing(entry)
    with patch.object(fleet.config, "_cfg_get", return_value=[]):
        assert not fleet._fleet_interpreter_path_is_missing(entry)


def test_fleet_retirement_scales_with_missing_binaries():
    root = config.HOME / "scale-fixture"
    root.mkdir()
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        connection.executemany(
            "INSERT INTO registered_interpreters(python_executable,venv_root,first_seen,last_seen) VALUES(?,?,?,?)",
            [(str(root / str(index) / "python"), str(root), IDENTITY_TIME, IDENTITY_TIME)
             for index in range(RETIREMENT_SCALE_COUNT)])
    started = time.monotonic()
    active = fleet.registered_interpreters(retire=True)
    elapsed = time.monotonic() - started
    assert elapsed < RETIREMENT_SCALE_SECONDS, elapsed
    assert not any(row["venv_root"] == str(root) for row in active)
    print(f"PASS {RETIREMENT_SCALE_COUNT} missing registrations retired in {elapsed:.3f}s")


def test_fleet_summary_does_not_retire_dead_consumer():
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        connection.execute("INSERT INTO consumers(pid,pid_create_time) VALUES(?,?)", (DEAD_PID, IDENTITY_TIME))
        before = tuple(connection.iterdump())
    with patch.object(fleet, "_classify_fleet_pid_identity", return_value=fleet._FLEET_PID_GONE):
        fleet.fleet_summary()
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        assert tuple(connection.iterdump()) == before


def test_shared_interpreter_requires_matching_environment_and_safe_deregistration():
    """A legacy resolved executable cannot impersonate or delete a sibling environment."""
    live_root = config.HOME / "live-environment"
    sibling_root = config.HOME / "removed-sibling"
    live_bin = live_root / "bin"
    live_bin.mkdir(parents=True)
    base = config.HOME / "shared-interpreter"
    base.touch()
    (live_bin / "python").symlink_to(base)
    sibling_executable = sibling_root / "bin" / "python"
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        connection.execute("INSERT INTO registered_interpreters(python_executable,venv_root,first_seen,last_seen) VALUES(?,?,?,?)",
                           (str(base), str(live_root), IDENTITY_TIME, IDENTITY_TIME))
    with patch.object(fleet.sys, "executable", str(live_bin / "python")), patch.object(fleet.sys, "prefix", str(sibling_root)):
        assert fleet.enforcing_interpreter_registration_status()["registered"] is False
    with patch.object(fleet.pathlib.Path, "resolve", autospec=True, side_effect=lambda path: base if path == sibling_executable else type(path)(os.path.abspath(path))):
        assert fleet.deregister_interpreter(sibling_executable)["removed"] is False
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        assert connection.execute("SELECT 1 FROM registered_interpreters WHERE venv_root=?", (str(live_root),)).fetchone()


def test_deregistration_reports_deleted_registration_identity():
    root = config.HOME / "reported-environment"
    binary = root / "bin" / "python"
    binary.parent.mkdir(parents=True)
    base = config.HOME / "reported-shared-interpreter"
    base.touch()
    binary.symlink_to(base)
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        connection.execute("INSERT INTO registered_interpreters(python_executable,venv_root,first_seen,last_seen) VALUES(?,?,?,?)",
                           (str(base), str(root), IDENTITY_TIME, IDENTITY_TIME))
    result = fleet.deregister_interpreter(binary)
    assert result["python_executable"] == str(binary)
    assert result["deleted"] == [{"python_executable": str(base), "venv_root": str(root)}]
    absent = fleet.deregister_interpreter(binary)
    assert absent["deleted"] == [] and absent["message"] == "No matching registration found."


def test_fleet_snapshot_retry_and_named_exhaustion():
    actual = fleet.sqlite_snapshot_source_evidence
    calls = []
    def transient_change(path):
        calls.append(path)
        result = actual(path)
        if len(calls) == 3:
            return None if result is not None else ((), b"changed")
        return result
    with patch.object(fleet, "sqlite_snapshot_source_evidence", side_effect=transient_change):
        assert fleet.running_consumers() is not None
        assert len(calls) > 4
    with patch.object(fleet, "_fleet_db", side_effect=RuntimeError(fleet.FLEET_SNAPSHOT_CHANGED)):
        row = fleet.running_consumers()[0]
        assert row["classification"] == "UNREVIEWED" and fleet.FLEET_SNAPSHOT_CHANGED in row["error"]
        assert fleet.fleet_summary()["unreviewed"] > 0


def _assert_fleet_read_only_snapshot_survives_wal_vanish(method_name, pid):
    with tempfile.TemporaryDirectory(dir=config.HOME) as registry_home, \
         patch.object(config, "HOME", Path(registry_home)):
        fleet._fleet_db().close()
        registry = config.HOME / "fleet.db"
        wal = registry.with_name(registry.name + "-wal")
        writer = sqlite3.connect(registry)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO consumers(pid,pid_create_time) VALUES(?,?)", (pid, IDENTITY_TIME))
        writer.commit()
        assert wal.exists()

        original = getattr(fleet.pathlib.Path, method_name)
        vanished = False

        def vanish_after_look(path, *args, **kwargs):
            nonlocal vanished
            if method_name == "exists":
                result = original(path, *args, **kwargs)
                if path == wal and result and not vanished:
                    vanished = True
                    writer.close()
                    wal.unlink(missing_ok=True)
                return result
            if path == wal and not vanished:
                vanished = True
                writer.close()
                wal.unlink(missing_ok=True)
            return original(path, *args, **kwargs)

        try:
            with patch.object(fleet.pathlib.Path, method_name, new=vanish_after_look):
                snapshot = fleet._fleet_db(read_only=True)
            try:
                assert vanished
                assert snapshot.execute("SELECT pid FROM consumers WHERE pid=?", (pid,)).fetchall() == [(pid,)]
            finally:
                snapshot.close()
        finally:
            writer.close()


def test_fleet_snapshot_wal_vanishes_between_exists_and_stat():
    _assert_fleet_read_only_snapshot_survives_wal_vanish("exists", WAL_VANISH_BEFORE_STAT_PID)


def test_fleet_snapshot_wal_vanishes_between_stat_and_read():
    _assert_fleet_read_only_snapshot_survives_wal_vanish("read_bytes", WAL_VANISH_BEFORE_READ_PID)


def test_fleet_large_device_registration_and_retirement():
    root = config.HOME / "large-device-environment"
    root.mkdir()
    executable = root / "python"
    actual_stat = fleet.pathlib.Path.stat

    def large_device_stat(path, *args, **kwargs):
        stat = actual_stat(path, *args, **kwargs)
        if path in (root, config.HOME):
            wrapped = SimpleNamespace(**{name: getattr(stat, name) for name in dir(stat) if name.startswith("st_")})
            wrapped.st_dev = FLEET_LARGE_DEVICE_IDENTITY
            return wrapped
        return stat

    with patch.object(fleet.sys, "executable", str(executable)), patch.object(fleet.sys, "prefix", str(root)), \
         patch.object(fleet.pathlib.Path, "stat", autospec=True, side_effect=large_device_stat):
        assert fleet.register_enforcing_interpreter(), fleet._registration_failure
        entry = next(row for row in fleet.registered_interpreters() if row["python_executable"] == str(executable))
        assert entry["venv_device"] < 0
        root.rmdir()
        assert fleet._fleet_interpreter_retirement_reason(entry) == fleet.FLEET_RETIRED_RECORDED_FS_REASON


def test_fleet_out_of_range_device_remains_registered():
    root = config.HOME / "invalid-device-environment"
    root.mkdir()
    executable = root / "python"
    actual_stat = fleet.pathlib.Path.stat

    def invalid_device_stat(path, *args, **kwargs):
        stat = actual_stat(path, *args, **kwargs)
        if path == root:
            wrapped = SimpleNamespace(**{name: getattr(stat, name) for name in dir(stat) if name.startswith("st_")})
            wrapped.st_dev = FLEET_LARGE_DEVICE_IDENTITY << 1
            return wrapped
        return stat

    with patch.object(fleet.sys, "executable", str(executable)), patch.object(fleet.sys, "prefix", str(root)), \
         patch.object(fleet.pathlib.Path, "stat", autospec=True, side_effect=invalid_device_stat):
        assert fleet.register_enforcing_interpreter(), fleet._registration_failure
        entry = next(row for row in fleet.registered_interpreters() if row["python_executable"] == str(executable))
        assert entry["venv_device"] is None
        root.rmdir()
        assert fleet._fleet_interpreter_retirement_reason(entry) is None


if __name__ == "__main__":
    test_fleet_retirement_records_dead_and_preserves_live()
    test_fleet_large_device_registration_and_retirement()
    test_fleet_out_of_range_device_remains_registered()
    test_missing_registered_interpreter_is_audited()
    test_missing_binary_retirement_and_reappearance()
    test_missing_interpreter_requires_mounted_location()
    test_legacy_retirement_trusted_boundary()
    test_fleet_retirement_scales_with_missing_binaries()
    test_fleet_summary_does_not_retire_dead_consumer()
    test_shared_interpreter_requires_matching_environment_and_safe_deregistration()
    test_deregistration_reports_deleted_registration_identity()
    test_fleet_snapshot_retry_and_named_exhaustion()
    test_fleet_snapshot_wal_vanishes_between_exists_and_stat()
    test_fleet_snapshot_wal_vanishes_between_stat_and_read()
    print("OK test_fleet_retirement_audit: 5 tests passed")
