"""Regression: a family cap must aggregate distinct intent names at admission."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-intent-family-cap-regression-")
import datetime
import os
from unittest.mock import patch
import json
import shlex

os.environ.pop("GATE_ALLOW", None)
from spendguard import calls, gate
from spendguard.store.configuration import config_store

FAMILY = "family-regression:"
CAP = 0.05
COST = 0.02
INTENTS = (FAMILY + "first", FAMILY + "second", FAMILY + "third")
now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
with calls._lock:
    for intent in INTENTS[:2]:
        calls._calls_db().execute("INSERT INTO calls(id, ts, intent, cost) VALUES(?,?,?,?)",
                                  (intent, now, intent, COST))
    calls._calls_db().commit()
with patch.object(config_store, "_cfg_get", return_value={FAMILY + "*": CAP}):
    try:
        gate._intent_door_gate(INTENTS[2], COST, "offline", "model")
    except gate.SpendGateRefused as refusal:
        assert "Intent budget ledger read failed" not in str(refusal)
        command = str(refusal).split("Raise the family value in: ", 1)[1]
        updated = json.loads(shlex.split(command)[-1])
        assert updated[FAMILY + "*"] >= COST * len(INTENTS)
        assert gate.intent_cap_refusals()[FAMILY + "*"] >= 1
        with open(gate.LOG) as audit:
            events = [json.loads(line) for line in audit]
        assert any(event.get("family") == FAMILY + "*" and event.get("decision") == "refused_intent_cap"
                   for event in events)
    else:
        raise AssertionError("family cap failed to aggregate the preceding intents")
print("PASS family cap aggregates distinct intents")

# Family and exact caps apply independently, and free or expired rows add no spend.
with calls._lock:
    db = calls._calls_db()
    db.execute("DELETE FROM calls")
    old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)).isoformat(timespec="seconds")
    db.execute("INSERT INTO calls(id, ts, intent, cost) VALUES(?,?,?,?)", ("expired", old, INTENTS[0], CAP))
    db.execute("INSERT INTO calls(id, ts, intent, cost) VALUES(?,?,?,?)", ("free", now, INTENTS[1], 0))
    db.commit()
with patch.object(config_store, "_cfg_get", return_value={FAMILY + "*": CAP, INTENTS[2]: COST / 2}):
    try:
        gate._intent_door_gate(INTENTS[2], COST, "offline", "model")
    except gate.SpendGateRefused as refusal:
        assert INTENTS[2] in str(refusal)
    else:
        raise AssertionError("exact cap was ignored when a family cap also applied")
with patch.object(config_store, "_cfg_get", return_value={FAMILY + "*": CAP}):
    gate._intent_door_gate(INTENTS[2], COST, "offline", "model")
print("PASS exact cap applies; zero-cost and expired calls consume no family budget")
