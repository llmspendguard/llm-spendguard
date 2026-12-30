"""Legacy ledger upgrade and idempotent violation replay after a committed write."""
import ast
import json
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import config
from spendguard.store.money_ledger.ledger_deadletter import append_spend_deadletter_event, drain_spend_deadletter_events
from spendguard.store.money_ledger.ledger import spend_deadletter_review_path
from spendguard.store.money_ledger import ledger_wal_maintenance

LEGACY_DDL_FIXTURE = Path(__file__).parent / "fixtures" / "ledger_v0_16_59_ddl.txt"
LEGACY_DDL_NAMES = frozenset(("_DDL_EVENTS", "_DDL_AUDIT", "_DDL_LOCKS"))
FIXTURE_SCOPE = "replay-identity-scope"
FIXTURE_LABEL = "replay-identity-label"
FIXTURE_SEQUENCE = 1
FIXTURE_PROCESS = os.getpid()
FIXTURE_RECORD = {"scope_id": FIXTURE_SCOPE, "sequence": FIXTURE_SEQUENCE,
                  "intent": "identity", "model": "fixture-model", "reserved": 1,
                  "settled": 2, "outcome": "usage_exceeded_reservation",
                  "late_violation": True, "process_id": FIXTURE_PROCESS}
MALFORMED_VIOLATIONS = ("invalid", [], 17, None, {"scope_id": FIXTURE_SCOPE})


def check_billed_replay_identity_and_legacy_upgrade():
    source = LEGACY_DDL_FIXTURE.read_text(encoding="utf-8")
    assignments = (node for node in ast.parse(source).body if isinstance(node, ast.Assign))
    ddl = {node.targets[0].id: ast.literal_eval(node.value) for node in assignments
           if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
           and node.targets[0].id in LEGACY_DDL_NAMES}
    assert ddl.keys() == LEGACY_DDL_NAMES
    path = Path(config.db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        for statement in ddl.values():
            connection.execute(statement)
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name='billed_violation_events'").fetchone()
    record = dict(FIXTURE_RECORD)
    with patch.object(ledger_wal_maintenance, "maintain_ledger_wal_if_due", side_effect=OSError("after commit")):
        try:
            config.record_billed_scope_violation(FIXTURE_LABEL, record, late=True)
        except OSError as error:
            assert str(error) == "after commit"
        else:
            raise AssertionError("post-commit failure not propagated")
    spool = Path(path).parent / "violation-replay-test.jsonl"
    append_spend_deadletter_event(spool, {"billed_violation_delivery_failure": {
        "scope_label": FIXTURE_LABEL, "violation": record, "late": True, "error": "after commit"}})
    assert drain_spend_deadletter_events([spool]) == {"committed": 1, "retained": 0, "promoted": 0, "errors": [], "retained_reasons": {}}
    config.record_billed_scope_violation(FIXTURE_LABEL, record, late=True)
    assert config.read_billed_scope_violations(FIXTURE_SCOPE) == [{**record, "late": True}]
    assert not spool.read_text()
    different = {**record, "process_id": os.getppid()}
    config.record_billed_scope_violation(FIXTURE_LABEL, different, late=True)
    assert config.read_billed_scope_violations(FIXTURE_SCOPE) == [
        {**record, "late": True}, {**different, "late": True}]
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM billed_violation_events").fetchone()[0] == 2
    print("PASS: 0.16.59 ledger upgraded; post-commit duplicate replay is idempotent")


def check_billed_existing_rows_survive_identity_upgrade():
    old_details = ({}, {}, {"scope_id": FIXTURE_SCOPE},
                   {"scope_id": FIXTURE_SCOPE, "sequence": FIXTURE_SEQUENCE},
                   {"scope_id": FIXTURE_SCOPE, "sequence": FIXTURE_SEQUENCE, "model": "different"})
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE billed_violation_events "
                           "(scope_label TEXT NOT NULL, detail TEXT NOT NULL, late INTEGER NOT NULL)")
        connection.executemany("INSERT INTO billed_violation_events VALUES (?,?,?)",
                               [(FIXTURE_LABEL, json.dumps(detail), 0) for detail in old_details])
        before = connection.execute("SELECT scope_label, detail, late FROM billed_violation_events ORDER BY rowid").fetchall()
        config._ensure_billed_violation_events(connection)
        after = connection.execute("SELECT scope_label, detail, late, event_key FROM billed_violation_events ORDER BY rowid").fetchall()
        assert [row[:3] for row in after] == before
        assert all(row[3] is None for row in after)
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE billed_violation_events "
                           "(scope_label TEXT NOT NULL, detail TEXT NOT NULL, late INTEGER NOT NULL)")
        connection.execute("CREATE UNIQUE INDEX billed_violation_event_identity ON billed_violation_events "
                           "(json_extract(detail,'$.scope_id'), json_extract(detail,'$.sequence'))")
        connection.execute("INSERT INTO billed_violation_events VALUES (?,?,?)",
                           (FIXTURE_LABEL, json.dumps(FIXTURE_RECORD), 0))
        config._ensure_billed_violation_events(connection)
        connection.execute("INSERT INTO billed_violation_events (scope_label,detail,late,event_key) VALUES (?,?,?,?)",
                           (FIXTURE_LABEL, json.dumps({**FIXTURE_RECORD, "process_id": os.getppid()}), 0, "distinct"))
        assert connection.execute("SELECT COUNT(*) FROM billed_violation_events").fetchone()[0] == 2
    print("PASS: legacy audit rows survive identity upgrade")


def check_billed_malformed_violation_replay_and_readers():
    spool = Path(config.db_path()).parent / "malformed-violations.jsonl"
    def envelope(violation):
        return {"billed_violation_delivery_failure": {"scope_label": FIXTURE_LABEL,
                "violation": violation, "late": True, "error": "fixture"}}
    invalid_lines = [json.dumps(envelope(value)) + "\n" for value in MALFORMED_VIOLATIONS]
    valid = {**FIXTURE_RECORD, "sequence": FIXTURE_SEQUENCE + 1}
    spool.write_text("".join(invalid_lines) + json.dumps(envelope(valid)) + "\n")
    report = drain_spend_deadletter_events([spool])
    assert report["retained"] == len(invalid_lines) and report["committed"] == 1
    assert spool.read_text() == ""
    reviewed = [json.loads(line) for line in spend_deadletter_review_path(spool).read_text().splitlines()]
    assert [item["row"] for item in reviewed] == invalid_lines
    assert all(item["reason"] for item in reviewed)
    assert {**valid, "late": True} in config.read_billed_scope_violations(FIXTURE_SCOPE)
    with sqlite3.connect(config.db_path()) as connection:
        connection.executemany("INSERT INTO billed_violation_events (scope_label, detail, late) VALUES (?,?,?)",
                               [(FIXTURE_LABEL, json.dumps(value), 0) for value in MALFORMED_VIOLATIONS])
        depth = sys.getrecursionlimit()
        connection.execute("INSERT INTO billed_violation_events (scope_label, detail, late) VALUES (?,?,?)",
                           (FIXTURE_LABEL, "[" * depth + "]" * depth, 0))
    stats = {}
    records = config.read_billed_scope_violations(FIXTURE_SCOPE, stats=stats)
    assert stats["unreadable_violation_rows"] == len(MALFORMED_VIOLATIONS) + 1
    assert {**valid, "late": True} in records
    from spendguard import bulkgate
    assert bulkgate.gate_status(FIXTURE_SCOPE)["unreadable_violation_rows"] == stats["unreadable_violation_rows"]
    print("PASS: malformed replay retained and unreadable ledger rows counted")


if __name__ == "__main__":
    check_billed_existing_rows_survive_identity_upgrade()
    check_billed_replay_identity_and_legacy_upgrade()
    check_billed_malformed_violation_replay_and_readers()
