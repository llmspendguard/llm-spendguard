"""Legacy eval history remains readable without request-path migration."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-gate-history-legacy-time-")

import sqlite3
import tempfile
from pathlib import Path

from spendguard.manage.admission.bulkgate import _initialize_gate_schema
from spendguard.store.spend_search.ledger_read import read_gate_eval_history


def test_legacy_gate_history_time_read_without_migration():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "ledger.sqlite"
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE gate_eval_history (id INTEGER PRIMARY KEY, intent TEXT, signature TEXT, "
                               "judge_model TEXT, bar TEXT, status TEXT NOT NULL, score REAL, cause TEXT, "
                               "n_sampled INTEGER, n_judged INTEGER, n_excluded INTEGER, timestamp REAL NOT NULL)")
            connection.execute("CREATE INDEX gate_eval_history_intent_signature "
                               "ON gate_eval_history(intent, signature, timestamp)")
            connection.execute("CREATE INDEX gate_eval_history_signature ON gate_eval_history(signature, timestamp)")
            connection.execute("INSERT INTO gate_eval_history (status, timestamp) VALUES (?, ?)", ("passed", 1.5))
        assert read_gate_eval_history(path=path)[0]["status"] == "passed"
        with sqlite3.connect(path) as connection:
            _initialize_gate_schema(connection)
            assert "timestamp_utc_ms" not in {row[1] for row in connection.execute(
                "PRAGMA table_xinfo(gate_eval_history)")}
        assert read_gate_eval_history(path=path)[0]["status"] == "passed"


if __name__ == "__main__":
    test_legacy_gate_history_time_read_without_migration()
    print("PASS")
