"""Legacy ledger upgrade and idempotent violation replay after a committed write."""
import ast
import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import patch

from spendguard import config
from spendguard.store.money_ledger.ledger_deadletter import append_spend_deadletter_event, drain_spend_deadletter_events
from spendguard.store.money_ledger import ledger_wal_maintenance

LEGACY_TAG = "v0.16.59"
LEGACY_LEDGER_SOURCE = "src/spendguard/store/money_ledger/ledger.py"
LEGACY_DDL_NAMES = frozenset(("_DDL_EVENTS", "_DDL_AUDIT", "_DDL_LOCKS"))
FIXTURE_SCOPE = "replay-identity-scope"
FIXTURE_LABEL = "replay-identity-label"
FIXTURE_SEQUENCE = 1


def check_billed_replay_identity_and_legacy_upgrade():
    source = subprocess.check_output(["git", "show", f"{LEGACY_TAG}:{LEGACY_LEDGER_SOURCE}"], text=True)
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
    record = {"scope_id": FIXTURE_SCOPE, "sequence": FIXTURE_SEQUENCE}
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
    assert drain_spend_deadletter_events([spool]) == {"committed": 1, "retained": 0, "errors": []}
    config.record_billed_scope_violation(FIXTURE_LABEL, record, late=True)
    assert config.read_billed_scope_violations(FIXTURE_SCOPE) == [{**record, "late": True}]
    assert not spool.read_text()
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM billed_violation_events").fetchone()[0] == 1
    print("PASS: 0.16.59 ledger upgraded; post-commit duplicate replay is idempotent")


if __name__ == "__main__":
    check_billed_replay_identity_and_legacy_upgrade()
