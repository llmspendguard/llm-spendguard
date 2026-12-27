"""Sync records live phase transitions and health associates them with the current run."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-saas-live-phase-")
import json
import fcntl
import pathlib
import tempfile
import threading
from unittest.mock import patch

from spendguard.egress import saas
from spendguard.platform import fleet, schedule
from _runner_budget_calibration import scaled_test_hang_guard_seconds


def test_saas_state_updates_preserve_concurrent_fields():
    latest = {"independent": "preserved"}
    with tempfile.TemporaryDirectory() as directory:
        state_path = pathlib.Path(directory) / "state.json"
        def simulate_locked_state_update(path, mutate, **kwargs):
            updated = mutate(dict(latest))
            latest.clear()
            latest.update(updated)
        with (patch.object(saas.config, "saas_state_path", return_value=state_path),
              patch.object(saas.config, "update_json", side_effect=simulate_locked_state_update)):
            saas._set_state(sync_phase={"phase": saas.SAAS_SYNC_PHASE.readiness})
    assert latest == {"independent": "preserved", "sync_phase": {"phase": saas.SAAS_SYNC_PHASE.readiness}}


def test_saas_state_writers_are_serialized():
    first_entered = threading.Event()
    second_attempted = threading.Event()
    release_first = threading.Event()
    active = []
    overlapped = []
    original_flock = fcntl.flock

    def observe_state_lock_attempt(handle, operation):
        if threading.current_thread() is second and operation == fcntl.LOCK_EX:
            second_attempted.set()
        return original_flock(handle, operation)

    def observe_state_update(path, mutate, **kwargs):
        active.append(True)
        if len(active) > 1:
            overlapped.append(True)
        if not first_entered.is_set():
            first_entered.set()
            assert release_first.wait(scaled_test_hang_guard_seconds())
        active.pop()
    with tempfile.TemporaryDirectory() as directory:
        state_path = pathlib.Path(directory) / "state.json"
        with (patch.object(saas.config, "saas_state_path", return_value=state_path),
              patch.object(saas.config, "update_json", side_effect=observe_state_update),
              patch.object(fcntl, "flock", side_effect=observe_state_lock_attempt)):
            def second_writer():
                saas._set_state(second=True)
            first = threading.Thread(target=saas._set_state, kwargs={"first": True})
            second = threading.Thread(target=second_writer)
            first.start()
            try:
                assert first_entered.wait(scaled_test_hang_guard_seconds())
                second.start()
                assert second_attempted.wait(scaled_test_hang_guard_seconds())
                assert not overlapped
            finally:
                release_first.set()
                first.join(scaled_test_hang_guard_seconds())
                if second.ident is not None:
                    second.join(scaled_test_hang_guard_seconds())
            assert not first.is_alive() and not second.is_alive()
    assert not overlapped, "concurrent state mutations overlapped"


def test_saas_live_phase_progress():
    with tempfile.TemporaryDirectory() as directory:
        state_path = pathlib.Path(directory) / "state.json"
        snapshots = []
        def observe_phase():
            snapshots.append(json.loads(state_path.read_text())["sync_phase"])
            raise ValueError("fixture failure")
        with patch.object(saas.config, "saas_state_path", return_value=state_path):
            try:
                saas.measure_saas_reconciliation_phase({}, saas.SAAS_SYNC_PHASE.readiness, observe_phase)
            except ValueError:
                pass
            else:
                raise AssertionError("failure swallowed")
            finished = json.loads(state_path.read_text())["sync_phase"]
            assert json.loads(state_path.read_text())["sync_phase_history"][finished["phase"]] == finished
        assert snapshots[0]["phase"] == saas.SAAS_SYNC_PHASE.readiness
        assert snapshots[0]["finished_at"] is None
        assert finished["finished_at"] >= finished["started_at"]


def test_saas_phase_state_failure_does_not_interrupt_sync():
    with patch.object(saas.config, "saas_state_path", side_effect=OSError("unavailable")):
        result = saas.measure_saas_reconciliation_phase({}, saas.SAAS_SYNC_PHASE.readiness, lambda: "completed")
    assert result == "completed"


def test_saas_hung_phase_provenance():
    now = 10000
    pid = 42
    started = now - 100
    record = {"phase": saas.SAAS_SYNC_PHASE.readiness, "pid": pid, "started_at": started, "finished_at": None,
              "create_time": "fixture", "psutil_version": "fixture"}
    plist = {"ProgramArguments": [__file__], "StartInterval": 10}
    timing = {"pid_at": now - 500, "activity_at": now, "activity_uncertain": False}
    with tempfile.TemporaryDirectory() as directory:
        state_path = pathlib.Path(directory) / "state.json"
        with (patch.object(fleet.config, "saas_state_path", return_value=state_path),
              patch.object(fleet, "_classify_fleet_pid_identity", return_value=fleet._FLEET_PID_VERIFIED_LIVE),
              patch.object(fleet, "launchd_health_exit_and_pid", return_value=(0, None, pid, 1)),
              patch.object(fleet, "launchd_health_record_run_observation", return_value=timing)):
            state_path.write_text(json.dumps({"sync_phase": record}))
            result = fleet.launchd_health_inspect_job(schedule.LABEL, plist, 1, now, 1)
            assert result["status"] == "RED" and record["phase"] in result["detail"] and "100" in result["detail"], result
            record["finished_at"] = now - 10
            state_path.write_text(json.dumps({"sync_phase": record}))
            result = fleet.launchd_health_inspect_job(schedule.LABEL, plist, 1, now, 1)
            assert f"between phases, after {record['phase']}" in result["detail"], result
            record["finished_at"] = None
            record["pid"] += 1
            state_path.write_text(json.dumps({"sync_phase": record}))
            result = fleet.launchd_health_inspect_job(schedule.LABEL, plist, 1, now, 1)
            assert "unknown" in result["detail"].lower(), result
            record["pid"] = pid
            state_path.write_text(json.dumps({"sync_phase": record}))
            with patch.object(fleet, "_classify_fleet_pid_identity", return_value=fleet._FLEET_PID_GONE):
                result = fleet.launchd_health_inspect_job(schedule.LABEL, plist, 1, now, 1)
                assert "unknown" in result["detail"].lower(), result
            state_path.unlink()
            result = fleet.launchd_health_inspect_job(schedule.LABEL, plist, 1, now, 1)
            assert "unknown" in result["detail"].lower(), result


if __name__ == "__main__":
    failures = []
    for check in (test_saas_state_updates_preserve_concurrent_fields, test_saas_state_writers_are_serialized,
                  test_saas_live_phase_progress, test_saas_phase_state_failure_does_not_interrupt_sync,
                  test_saas_hung_phase_provenance):
        try:
            check()
        except Exception as error:
            failures.append((check.__name__, repr(error)))
    assert not failures, failures
