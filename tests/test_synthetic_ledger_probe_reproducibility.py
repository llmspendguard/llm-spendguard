"""The synthetic ledger probe preserves dimensions, counts and seeded values."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-synthetic-ledger-probe-")

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

PROBE_EVENT_COUNT = 120
PROBE_CALL_COUNT = 125
PROBE_PROJECT_COUNT = 3
PROBE_INTENT_COUNT = 4
PROBE_DAY_COUNT = 5
PROBE_SEED = 42
PROBE_END_DAY = "2026-12-16"


def synthetic_probe_snapshot(root, seed):
    home = root / "home"
    ledger_home = home / "ledger"
    environment = os.environ.copy()
    environment.update(HOME=str(home), SPENDGUARD_HOME=str(ledger_home), PYTHONUSERBASE=str(root / "user"))
    script = Path(__file__).resolve().parents[1] / "scripts/probe/generate_synthetic_ledger.py"
    command = [sys.executable, str(script), "--home", str(ledger_home), "--events", str(PROBE_EVENT_COUNT),
               "--calls", str(PROBE_CALL_COUNT), "--projects", str(PROBE_PROJECT_COUNT),
               "--intents", str(PROBE_INTENT_COUNT), "--days", str(PROBE_DAY_COUNT),
               "--seed", str(seed), "--end-day", PROBE_END_DAY]
    result = subprocess.run(command, env=environment, check=True, capture_output=True, text=True)
    with sqlite3.connect(json.loads(result.stdout)["ledger"]) as connection:
        events = connection.execute("SELECT id, day, project_primary, intent, realtime_usd_nano "
                                    "FROM spend_events ORDER BY id").fetchall()
        calls = connection.execute("SELECT id, substr(ts, 1, 10), project, intent, cost_nano "
                                   "FROM calls ORDER BY id").fetchall()
        recorded = connection.execute(
            "SELECT COUNT(*) FROM calls JOIN decisions ON decisions.call_id=calls.id "
            "WHERE calls.pid IS NOT NULL AND calls.python_executable IS NOT NULL "
            "AND calls.served_model=calls.model AND decisions.project=calls.project "
            "AND decisions.intent=calls.intent").fetchone()[0]
        assert recorded == PROBE_CALL_COUNT
    return events, calls


def test_synthetic_ledger_probe_counts_and_seed_reproducibility():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        first = synthetic_probe_snapshot(root / "first", PROBE_SEED)
        repeated = synthetic_probe_snapshot(root / "repeated", PROBE_SEED)
        changed = synthetic_probe_snapshot(root / "changed", PROBE_SEED + 1)
    assert first == repeated
    assert first != changed
    for rows, count in zip(first, (PROBE_EVENT_COUNT, PROBE_CALL_COUNT)):
        assert len(rows) == count
        assert len({row[1] for row in rows}) == PROBE_DAY_COUNT
        assert len({row[2] for row in rows}) == PROBE_PROJECT_COUNT
        assert len({row[3] for row in rows}) == PROBE_INTENT_COUNT
        assert all(row[4] > 0 for row in rows)


if __name__ == "__main__":
    test_synthetic_ledger_probe_counts_and_seed_reproducibility()
    print("[PASS] synthetic ledger counts and seeded reproducibility")
