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
PROBE_INCOMPLETE_SHARE = 0.4
PROBE_EXTERNAL_SHARE = 0.3
PROBE_META_SHARE = 0.3
PROBE_MAINTENANCE_DEADLINE = 1.0
PROBE_ESTIMATE_PER_PROJECT = 1.0


def synthetic_probe_snapshot(root, seed, parity=False):
    home = root / "home"
    ledger_home = home / "ledger"
    environment = os.environ.copy()
    environment.update(HOME=str(home), SPENDGUARD_HOME=str(ledger_home), PYTHONUSERBASE=str(root / "user"))
    script = Path(__file__).resolve().parents[1] / "scripts/probe/generate_synthetic_ledger.py"
    command = [sys.executable, str(script), "--home", str(ledger_home), "--events", str(PROBE_EVENT_COUNT),
               "--calls", str(PROBE_CALL_COUNT), "--projects", str(PROBE_PROJECT_COUNT),
               "--intents", str(PROBE_INTENT_COUNT), "--days", str(PROBE_DAY_COUNT),
               "--seed", str(seed), "--end-day", PROBE_END_DAY]
    if parity:
        command += ["--incomplete-share", str(PROBE_INCOMPLETE_SHARE),
                    "--external-share", str(PROBE_EXTERNAL_SHARE), "--meta-share", str(PROBE_META_SHARE)]
    result = subprocess.run(command, env=environment, check=True, capture_output=True, text=True)
    if parity:
        with sqlite3.connect(json.loads(result.stdout)["ledger"]) as fixture:
            external, meta = fixture.execute(
                "SELECT SUM(COALESCE(external_usd_nano,0)), "
                "SUM(CASE WHEN is_meta=1 THEN COALESCE(realtime_usd_nano,0) ELSE 0 END) FROM spend_events"
            ).fetchone()
            incomplete, floor = fixture.execute(
                "SELECT COUNT(*),SUM(input_cost_floor_nano) FROM calls WHERE settlement_complete=0"
            ).fetchone()
            assert external > 0 and meta > 0 and incomplete > 0 and floor > 0
        measurement = script.with_name("measure_project_ledger_rollups.py")
        base = [sys.executable, str(measurement), "--home", str(ledger_home),
                "--deadline", str(PROBE_MAINTENANCE_DEADLINE), "--projects", str(PROBE_PROJECT_COUNT),
                "--days", str(PROBE_DAY_COUNT)]
        subprocess.run(base + ["--phase", "backfill"], env=environment, check=True, capture_output=True, text=True)
        parity_result = subprocess.run(base + ["--phase", "parity"], env=environment, check=True,
                                       capture_output=True, text=True)
        comparison = json.loads(parity_result.stdout)
        assert comparison["mismatches"] == 0, comparison
        assert all(comparison["category_counts"]), comparison
        assert comparison["incomplete_calls"] > 0, comparison
        with sqlite3.connect(json.loads(result.stdout)["ledger"]) as fixture:
            return (fixture.execute("SELECT id, day, project_primary, intent, realtime_usd_nano, "
                                    "external_usd_nano, is_meta FROM spend_events ORDER BY id").fetchall(),
                    fixture.execute("SELECT id, ts, project, intent, cost_nano, settlement_complete, "
                                    "input_cost_floor_nano FROM calls ORDER BY id").fetchall())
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


def test_synthetic_project_rollup_component_parity():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        first = synthetic_probe_snapshot(root / "first", PROBE_SEED, parity=True)
        repeated = synthetic_probe_snapshot(root / "repeated", PROBE_SEED, parity=True)
        assert first == repeated


def test_synthetic_receipt_axes_include_estimates_and_zero_project():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        home, ledger_home = root / "home", root / "ledger"
        environment = os.environ.copy()
        environment.update(HOME=str(home), SPENDGUARD_HOME=str(ledger_home), PYTHONUSERBASE=str(root / "user"))
        script = Path(__file__).resolve().parents[1] / "scripts/probe/generate_synthetic_ledger.py"
        command = [sys.executable, str(script), "--home", str(ledger_home), "--events", str(PROBE_EVENT_COUNT),
                   "--calls", str(PROBE_CALL_COUNT), "--projects", str(PROBE_PROJECT_COUNT),
                   "--intents", str(PROBE_INTENT_COUNT), "--days", str(PROBE_DAY_COUNT),
                   "--seed", str(PROBE_SEED), "--end-day", PROBE_END_DAY,
                   "--estimate-per-project", str(PROBE_ESTIMATE_PER_PROJECT), "--zero-spend-project"]
        result = subprocess.run(command, env=environment, check=True, capture_output=True, text=True)
        with sqlite3.connect(json.loads(result.stdout)["ledger"]) as fixture:
            rows = fixture.execute(
                "SELECT project_primary, SUM(CASE WHEN is_meta=0 THEN COALESCE(realtime_usd_nano,0) "
                "+ COALESCE(est_chat_usd_nano,0) ELSE 0 END) FROM spend_events GROUP BY project_primary"
            ).fetchall()
        assert len(rows) == PROBE_PROJECT_COUNT
        assert sum(amount == 0 for _, amount in rows) == 1
        assert sum(amount > 0 for _, amount in rows) == PROBE_PROJECT_COUNT - 1


if __name__ == "__main__":
    test_synthetic_ledger_probe_counts_and_seed_reproducibility()
    test_synthetic_project_rollup_component_parity()
    test_synthetic_receipt_axes_include_estimates_and_zero_project()
    print("[PASS] synthetic ledger counts and seeded reproducibility")
