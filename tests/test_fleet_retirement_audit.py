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


if __name__ == "__main__":
    test_fleet_retirement_records_dead_and_preserves_live()
    test_missing_registered_interpreter_is_audited()
    test_unreachable_environment_is_not_retired()
    test_fleet_mount_and_dangling_interpreter_are_not_retired()
    test_fleet_summary_does_not_retire_dead_consumer()
    print("OK test_fleet_retirement_audit: 5 tests passed")
