"""Recorded judge readiness honors every health event and unknown failure time."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-judge-health-order-")

import datetime
import contextlib
import io
import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard import lane_balance
from spendguard.manage.admission import gate, bulkgate
from spendguard.platform import lanes
from spendguard.store import configuration

HEALTH_ORDER_LANE = "health-order-lane"
HEALTH_ORDER_JUDGE = "health-order-judge"


def judge_health_event_state(reachable, health_timestamp, probe_ok, probe_timestamp, source="sweep", *, details=False):
    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "health.sqlite"
        probe = Path(directory) / "probe.json"
        probe.write_text(json.dumps({HEALTH_ORDER_LANE: {"ok": probe_ok, "ts": probe_timestamp}}))
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE lane_health (resource TEXT PRIMARY KEY, kind TEXT, reachable INTEGER, "
                               "reason TEXT, fix TEXT, command TEXT, source TEXT, ts TEXT, failure_kind TEXT)")
            connection.execute("INSERT INTO lane_health VALUES (?,?,?,?,?,?,?,?,?)",
                               (HEALTH_ORDER_LANE, "lane", reachable, "failure evidence", None, None,
                                source, health_timestamp, "auth"))
        with (patch.object(configuration, "db_path", return_value=database),
              patch.object(lanes, "_probe_cache_path", return_value=probe),
              patch.object(lane_balance._reference_data_accessors, "resolve_lanes", return_value=[HEALTH_ORDER_LANE]),
              patch.object(lane_balance._reference_data_accessors, "resolve_lane_provider", return_value=HEALTH_ORDER_LANE),
              patch.object(lane_balance._reference_data_accessors, "resolve_lane_model_ids", return_value=[]),
              patch.object(lane_balance._reference_data_accessors, "resolve_configured_base", return_value=None),
              patch.object(lane_balance._execution_accessors, "resolve_provider_for", return_value=HEALTH_ORDER_LANE)):
            return lane_balance.recorded_lane_gate_judge_state(HEALTH_ORDER_JUDGE, include_details=details)


def test_judge_unknown_health_failure_time_is_never_discarded():
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for timestamp in (None, "not-a-time"):
        _, state, recorded, _, details = judge_health_event_state(0, timestamp, True, now, details=True)
        assert state is False and recorded == timestamp, (state, recorded)
        output = io.StringIO()
        with (patch.object(bulkgate, "require_eval", return_value=True),
              patch.object(lane_balance, "resolve_lane_gate_judge", return_value=(HEALTH_ORDER_JUDGE, "test")),
              patch.object(lane_balance, "recorded_lane_gate_judge_state",
                           return_value=(HEALTH_ORDER_LANE, state, recorded, [], details)),
              contextlib.redirect_stdout(output)):
            gate._report_doctor_eval_judge_policy()
        assert "NOT READY: failure, time unknown" in output.getvalue()
        assert "failure, time unknown: failure evidence" in output.getvalue()


def test_judge_unknown_probe_failure_time_is_never_discarded():
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for timestamp in (None, "not-a-time"):
        _, state, recorded, _ = judge_health_event_state(1, now, False, timestamp)
        assert state is False and recorded == (timestamp or ""), (state, recorded)


def test_judge_new_probe_success_supersedes_event_auth_failure():
    now = datetime.datetime.now(datetime.timezone.utc)
    older = (now - datetime.timedelta(minutes=1)).isoformat()
    newer = now.isoformat()
    _, state, recorded, _ = judge_health_event_state(0, older, True, newer, source="event-auth")
    assert state is True and recorded == newer, (state, recorded)


def test_judge_successful_health_event_supersedes_failed_probe():
    now = datetime.datetime.now(datetime.timezone.utc)
    older = (now - datetime.timedelta(minutes=1)).isoformat()
    newer = now.isoformat()
    _, state, recorded, _ = judge_health_event_state(1, newer, False, older)
    assert state is True and recorded == newer, (state, recorded)


if __name__ == "__main__":
    test_judge_unknown_health_failure_time_is_never_discarded()
    test_judge_unknown_probe_failure_time_is_never_discarded()
    test_judge_new_probe_success_supersedes_event_auth_failure()
    test_judge_successful_health_event_supersedes_failed_probe()
