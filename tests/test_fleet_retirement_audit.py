"""Dead identities are retired durably; living identities remain active."""
import os
import sqlite3
import sys
import tempfile
from unittest.mock import patch

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="fleet-retirement-")
    os.execv(sys.executable, [sys.executable, *sys.argv])

from spendguard import config, fleet

DEAD_PID = 81901
LIVE_PID = 81902
IDENTITY_TIME = "1234"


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
        assert (missing_python, fleet.FLEET_RETIRED_INTERPRETER_REASON) in connection.execute(
            "SELECT identity,reason FROM fleet_retirement_audit"
        ).fetchall()


def test_unreachable_environment_is_not_retired():
    unavailable_root = config.HOME / "unmounted-volume" / "environment"
    unavailable_python = str(unavailable_root / "bin" / "python")
    assert not fleet._fleet_interpreter_path_is_missing(
        {"python_executable": unavailable_python, "venv_root": str(unavailable_root)})
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        connection.execute(
            "INSERT INTO registered_interpreters(python_executable,venv_root,first_seen,last_seen) VALUES(?,?,?,?)",
            (unavailable_python, str(unavailable_root), IDENTITY_TIME, IDENTITY_TIME),
        )
    assert unavailable_python in {row["python_executable"] for row in fleet.registered_interpreters(retire=True)}
    with sqlite3.connect(config.HOME / "fleet.db") as connection:
        assert not connection.execute("SELECT 1 FROM fleet_retirement_audit WHERE identity=?", (unavailable_python,)).fetchone()


def test_fleet_mount_and_dangling_interpreter_are_not_retired():
    mount = config.HOME / "mount"
    mount.mkdir()
    unavailable = {"venv_root": str(mount / "env"), "python_executable": str(mount / "env" / "bin" / "python"),
                   "venv_device": mount.stat().st_dev + 1}
    assert not fleet._fleet_interpreter_path_is_missing(unavailable)
    root = mount / "env"
    (root / "bin").mkdir(parents=True)
    executable = root / "bin" / "python"
    executable.symlink_to(mount / "unavailable-base")
    unavailable["venv_device"] = root.stat().st_dev
    assert not fleet._fleet_interpreter_path_is_missing(unavailable)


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


if __name__ == "__main__":
    test_fleet_retirement_records_dead_and_preserves_live()
    test_missing_registered_interpreter_is_audited()
    test_unreachable_environment_is_not_retired()
    test_fleet_mount_and_dangling_interpreter_are_not_retired()
    test_fleet_summary_does_not_retire_dead_consumer()
    test_shared_interpreter_requires_matching_environment_and_safe_deregistration()
    test_fleet_snapshot_retry_and_named_exhaustion()
    print("OK test_fleet_retirement_audit: 5 tests passed")
