"""Doctor reports recorded eval judge lane state without probing."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-doctor-eval-judge-")

import contextlib
import io
import datetime
import inspect
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.admission import gate, bulkgate
from spendguard import lane_balance

JUDGE = "fixture-judge"
READY_LANE = "ready-lane"
READY_MODEL = "ready-model"


def _doctor_recorded_output(state, timestamp):
    output = io.StringIO()
    with (patch.object(bulkgate, "require_eval", return_value=True),
          patch.object(lane_balance, "resolve_lane_gate_judge", return_value=(JUDGE, "pinned")),
          patch.object(lane_balance, "recorded_lane_gate_judge_state", return_value=("judge-lane", state, timestamp, [(READY_LANE, [READY_MODEL])], {"status": True, "fresh": False}), create=True),
          patch.object(lane_balance, "_preflight_lane_gate_judge", side_effect=AssertionError("writes")),
          contextlib.redirect_stdout(output)):
        gate._report_doctor_eval_judge_policy()
    return output.getvalue()


def test_doctor_eval_judge_not_required():
    with patch.object(bulkgate, "require_eval", return_value=False), \
         patch.object(lane_balance, "resolve_lane_gate_judge") as resolve:
        gate._report_doctor_eval_judge_policy()
    resolve.assert_not_called()


def test_doctor_pinned_judge_lane_not_ready():
    output = _doctor_recorded_output(False, "2026-12-01T00:00:00+00:00")
    assert "🔴" in output and JUDGE in output and READY_LANE in output and READY_MODEL in output
    assert "--eval-model" in output and "gate.eval_model" in output and "ago" in output


def test_doctor_pinned_judge_lane_ready():
    output = _doctor_recorded_output(True, "2026-12-01T00:00:00+00:00")
    assert "🔴" not in output and JUDGE in output and "READY" in output and "ago" in output


def test_doctor_judge_lane_no_record():
    output = _doctor_recorded_output(None, "")
    assert "🟡" in output and "eval judge readiness not checked yet; run spendguard lanes --probe" in output


def test_recorded_judge_state_uses_cache_and_health():
    from spendguard.platform import platform_accessors
    rows = [{"kind": "lane", "resource": "bad-lane", "ts": "2026-12-01T00:00:00+00:00"},
            {"kind": "metered", "resource": READY_LANE, "ts": "2026-12-01T00:00:00+00:00"}]
    fresh = datetime.datetime.now(datetime.timezone.utc).isoformat()
    observations = {"bad-lane": (True, fresh), READY_LANE: (True, fresh)}
    from spendguard.analyze import measurement
    with (patch.object(measurement, "health_reds", return_value=rows) as health,
          patch.object(platform_accessors, "resolve__last_probe_ok", side_effect=lambda lane, **kw: observations[lane]),
          patch.object(lane_balance._reference_data_accessors, "resolve_lanes", return_value=list(observations)),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_provider", side_effect=lambda lane: lane),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_model_ids", return_value=[READY_MODEL]),
          patch.object(lane_balance._reference_data_accessors, "resolve_configured_base", return_value=READY_MODEL),
          patch.object(lane_balance._execution_accessors, "resolve_provider_for", return_value="bad-lane")):
        lane, state, timestamp, candidates = lane_balance.recorded_lane_gate_judge_state(JUDGE)
    assert (lane, state, timestamp) == ("bad-lane", True, fresh)
    assert candidates == [("bad-lane", [READY_MODEL]), (READY_LANE, [READY_MODEL])]
    health.assert_called_once_with(read_only=True, resources=[("lane", lane) for lane in observations],
                                   include_success=True)


def check_eval_judge_recorded_freshness_and_candidates(case):
    from spendguard import reliability
    from spendguard.platform import platform_accessors, lanes
    now = datetime.datetime.now(datetime.timezone.utc)
    freshness = inspect.signature(reliability.health_reds).parameters["since_hours"].default
    stale = (now - datetime.timedelta(hours=freshness + 1)).isoformat()
    fresh = now.isoformat()
    observations = {"stale": (True, stale), "malformed": ("false", fresh),
                    "ready": (True, fresh), "failed": (True, stale)}
    from spendguard.analyze import measurement
    with (patch.object(measurement, "health_reds", return_value=[]),
          patch.object(platform_accessors, "resolve__last_probe_ok", side_effect=lambda lane, **kw: observations[lane]),
          patch.object(lane_balance._reference_data_accessors, "resolve_lanes", return_value=list(observations)),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_provider", side_effect=lambda lane: lane),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_model_ids", return_value=["served", "unserved", "cooling"]),
          patch.object(lane_balance._reference_data_accessors, "resolve_configured_base", return_value=None),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_unserved_ids", return_value=["unserved"]),
          patch.object(lane_balance._execution_accessors, "resolve__lane_model_cooling", side_effect=lambda lane, model: model == "cooling")):
        for name in (case,):
            with patch.object(lane_balance._execution_accessors, "resolve_provider_for", return_value=name):
                _, state, stamp, candidates = lane_balance.recorded_lane_gate_judge_state(JUDGE)
            assert state is (True if name == "ready" else None) and stamp == observations[name][1]
            assert candidates[0][1] == ["served"]
            formatted = lane_balance.format_recorded_judge_candidates(candidates)
            assert "served" in formatted and "unserved" in formatted and "cooling" in formatted
            assert "excluded" in formatted
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "probe.json"
        path.write_text(json.dumps({"lane": {"ok": "false", "ts": fresh}}))
        with patch.object(lanes, "_probe_cache_path", return_value=path):
            assert lanes._last_probe_ok("lane", strict=True)[0] is not True
    assert "last success" in _doctor_recorded_output(None, stale) and "stale" in _doctor_recorded_output(None, stale)


def test_eval_judge_stale_success():
    check_eval_judge_recorded_freshness_and_candidates("stale")


def test_eval_judge_malformed_success():
    check_eval_judge_recorded_freshness_and_candidates("malformed")


def test_eval_judge_expired_failure():
    import sqlite3
    from spendguard import reliability
    from spendguard.platform import lanes
    from spendguard.analyze import measurement
    from spendguard.store import configuration

    now = datetime.datetime.now(datetime.timezone.utc)
    freshness = inspect.signature(reliability.health_reds).parameters["since_hours"].default
    failure_time = now - datetime.timedelta(hours=freshness + 1)
    success_time = failure_time - datetime.timedelta(hours=1)
    lane = "expired-failure-lane"
    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "health.sqlite"
        probe = Path(directory) / "probe.json"
        probe.write_text(json.dumps({lane: {"ok": True, "ts": success_time.isoformat()}}))
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE lane_health (resource TEXT PRIMARY KEY, kind TEXT, reachable INTEGER, "
                               "reason TEXT, fix TEXT, command TEXT, source TEXT, ts TEXT, failure_kind TEXT)")
            connection.execute("INSERT INTO lane_health VALUES (?,?,?,?,?,?,?,?,?)",
                               (lane, "lane", 0, "failed", None, None, "sweep", failure_time.isoformat(), None))
        with (patch.object(measurement, "health_reds", reliability.health_reds),
              patch.object(configuration, "db_path", return_value=database),
              patch.object(lanes, "_probe_cache_path", return_value=probe),
              patch.object(lane_balance._reference_data_accessors, "resolve_lanes", return_value=[lane]),
              patch.object(lane_balance._reference_data_accessors, "resolve_lane_provider", return_value=lane),
              patch.object(lane_balance._execution_accessors, "resolve_provider_for", return_value=lane)):
            assert reliability.health_reds(read_only=True) == []
            actual_lane, state, timestamp, candidates = lane_balance.recorded_lane_gate_judge_state(JUDGE)
        assert (actual_lane, state, timestamp, candidates) == (lane, False, failure_time.isoformat(), [])


def check_eval_judge_failure_detail(timestamp, expected):
    from spendguard.analyze import measurement
    from spendguard.platform import platform_accessors
    row = {"kind": "lane", "resource": READY_LANE, "ts": timestamp,
           "reachable": 0, "reason": "authentication failed"}
    output = io.StringIO()
    with (patch.object(measurement, "health_reds", return_value=[row]),
          patch.object(platform_accessors, "resolve__last_probe_ok", return_value=(None, "")),
          patch.object(lane_balance._reference_data_accessors, "resolve_lanes", return_value=[READY_LANE]),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_provider", return_value=READY_LANE),
          patch.object(lane_balance._execution_accessors, "resolve_provider_for", return_value=READY_LANE),
          patch.object(bulkgate, "require_eval", return_value=True),
          patch.object(lane_balance, "resolve_lane_gate_judge", return_value=(JUDGE, "pinned")),
          contextlib.redirect_stdout(output)):
        gate._report_doctor_eval_judge_policy()
    assert expected in output.getvalue() and "authentication failed" in output.getvalue()
    if timestamp:
        assert "(stale)" in output.getvalue()

def test_eval_judge_stale_failure_detail():
    from spendguard.analyze import measurement
    freshness = inspect.signature(measurement.health_reds).parameters["since_hours"].default
    stale = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=freshness + 1)).isoformat()
    check_eval_judge_failure_detail(stale, "last check failed at")


def test_eval_judge_undated_failure_detail():
    check_eval_judge_failure_detail(None, "failure, time unknown")


def test_eval_judge_candidate_exclusions():
    check_eval_judge_recorded_freshness_and_candidates("ready")


def test_eval_judge_newer_failure_survives_cooldown():
    import sqlite3
    from spendguard import reliability
    from spendguard.analyze import measurement
    from spendguard.platform import lanes
    from spendguard.store import configuration

    now = datetime.datetime.now(datetime.timezone.utc)
    success = (now - datetime.timedelta(minutes=10)).isoformat()
    failure = (now - datetime.timedelta(minutes=5)).isoformat()
    lane = "failure-after-success"
    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "health.sqlite"
        probe = Path(directory) / "probe.json"
        probe.write_text(json.dumps({lane: {"ok": True, "ts": success}}))
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE lane_health (resource TEXT PRIMARY KEY, kind TEXT, reachable INTEGER, "
                               "reason TEXT, fix TEXT, command TEXT, source TEXT, ts TEXT, failure_kind TEXT)")
            connection.execute("INSERT INTO lane_health VALUES (?,?,?,?,?,?,?,?,?)",
                               (lane, "lane", 0, "failed", None, None, "event", failure, None))
        with (patch.object(configuration, "db_path", return_value=database),
              patch.object(lanes, "_probe_cache_path", return_value=probe),
              patch.object(reliability._execution_accessors, "resolve__lane_cooling", return_value=False),
              patch.object(measurement, "health_reds", reliability.health_reds),
              patch.object(lane_balance._reference_data_accessors, "resolve_lanes", return_value=[lane]),
              patch.object(lane_balance._reference_data_accessors, "resolve_lane_provider", return_value=lane),
              patch.object(lane_balance._execution_accessors, "resolve_provider_for", return_value=lane)):
            reds = reliability.health_reds(read_only=True, resources=[("lane", lane)])
            assert reds, (database, failure, reds)
            actual_lane, state, timestamp, candidates = lane_balance.recorded_lane_gate_judge_state(JUDGE)
        assert (actual_lane, state, timestamp, candidates) == (lane, False, failure, []), (actual_lane, state, timestamp, candidates)


def test_eval_judge_health_store_conditions_with_recorded_probe():
    import sqlite3
    from spendguard import reliability
    from spendguard.analyze import measurement
    from spendguard.store import configuration
    from spendguard.platform import platform_accessors

    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "health.sqlite"
        for store_state in ("missing", "missing-table", "unreadable"):
            if store_state == "missing-table":
                with sqlite3.connect(database):
                    pass
            elif store_state == "unreadable":
                database.write_bytes(b"invalid sqlite database")
            output = io.StringIO()
            with (patch.object(configuration, "db_path", return_value=database),
                  patch.object(measurement, "health_reds", reliability.health_reds),
                  patch.object(bulkgate, "require_eval", return_value=True),
                  patch.object(lane_balance, "resolve_lane_gate_judge", return_value=(JUDGE, "pinned")),
                  patch.object(lane_balance._reference_data_accessors, "resolve_lanes", return_value=[READY_LANE]),
                  patch.object(lane_balance._reference_data_accessors, "resolve_lane_provider", return_value=READY_LANE),
                  patch.object(lane_balance._execution_accessors, "resolve_provider_for", return_value=READY_LANE),
                  patch.object(platform_accessors, "resolve__last_probe_ok",
                               return_value=(True, datetime.datetime.now(datetime.timezone.utc).isoformat())),
                  contextlib.redirect_stdout(output)):
                gate._report_doctor_eval_judge_policy()
            if store_state == "unreadable":
                assert "health store unreadable:" in output.getvalue() and "🟢" not in output.getvalue()
            else:
                assert "🟢" in output.getvalue() and "READY" in output.getvalue()


def check_judge_absent_or_corrupt_store(store_state):
    import sqlite3
    from spendguard import reliability
    from spendguard.analyze import measurement
    from spendguard.platform import lanes
    from spendguard.store import configuration

    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "health.sqlite"
        if store_state == "empty":
            with sqlite3.connect(database) as connection:
                connection.execute("CREATE TABLE lane_health (resource TEXT PRIMARY KEY, kind TEXT, reachable INTEGER, "
                                   "reason TEXT, fix TEXT, command TEXT, source TEXT, ts TEXT, failure_kind TEXT)")
        elif store_state == "corrupt":
            database.write_bytes(b"invalid sqlite database")
        output = io.StringIO()
        with (patch.object(configuration, "db_path", return_value=database),
              patch.object(lanes, "_probe_cache_path", return_value=Path(directory) / "missing-probe"),
              patch.object(measurement, "health_reds", reliability.health_reds),
              patch.object(bulkgate, "require_eval", return_value=True),
              patch.object(lane_balance, "resolve_lane_gate_judge", return_value=(JUDGE, "pinned")),
              patch.object(lane_balance._reference_data_accessors, "resolve_lanes", return_value=[READY_LANE]),
              patch.object(lane_balance._reference_data_accessors, "resolve_lane_provider", return_value=READY_LANE),
              patch.object(lane_balance._execution_accessors, "resolve_provider_for", return_value=READY_LANE),
              contextlib.redirect_stdout(output)):
            gate._report_doctor_eval_judge_policy()
        result = output.getvalue()
        if store_state == "corrupt":
            assert "health store unreadable:" in result and "NOT READY" in result
        else:
            assert "eval judge readiness not checked yet; run spendguard lanes --probe" in result
        assert "🟢" not in result
        if store_state != "corrupt":
            assert "pin with --eval-model" in result


def test_eval_judge_absent_or_empty_store_is_not_checked():
    for store_state in ("empty", "absent"):
        check_judge_absent_or_corrupt_store(store_state)


def test_eval_judge_corrupt_store_is_unreadable():
    check_judge_absent_or_corrupt_store("corrupt")


def test_doctor_judge_readiness_flows_through_health_causes():
    from spendguard import reliability

    for state, timestamp, expected_kind, expected_outcome in (
        (True, "", "ok", "ok"),
        (False, "", "failure", "failed"),
        (None, "", "warning", "warn"),
    ):
        with (patch.object(bulkgate, "require_eval", return_value=True),
              patch.object(lane_balance, "resolve_lane_gate_judge", return_value=(JUDGE, "pinned")),
              patch.object(lane_balance, "recorded_lane_gate_judge_state",
                           return_value=(READY_LANE, state, timestamp, [], {})),
              contextlib.redirect_stdout(io.StringIO())):
            cause = gate._report_doctor_eval_judge_policy()
        result = {"causes": [cause]}
        reliability.sweep_outcome(result)
        assert cause["kind"] == expected_kind
        assert result["outcome"] == expected_outcome
        assert result["causes"] == [cause]


if __name__ == "__main__":
    test_doctor_judge_readiness_flows_through_health_causes()
    test_doctor_eval_judge_not_required()
    test_doctor_pinned_judge_lane_not_ready()
    test_doctor_pinned_judge_lane_ready()
    test_doctor_judge_lane_no_record()
    test_recorded_judge_state_uses_cache_and_health()
    test_eval_judge_stale_success()
    test_eval_judge_malformed_success()
    test_eval_judge_expired_failure()
    test_eval_judge_stale_failure_detail()
    test_eval_judge_undated_failure_detail()
    test_eval_judge_candidate_exclusions()
    test_eval_judge_newer_failure_survives_cooldown()
    test_eval_judge_health_store_conditions_with_recorded_probe()
    test_eval_judge_absent_or_empty_store_is_not_checked()
    test_eval_judge_corrupt_store_is_unreadable()
