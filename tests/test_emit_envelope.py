"""The event message envelope (emit.envelope) — every emitted event is a versioned, typed, id'd, timestamped
message { v, type, id, ts, ...payload }. Pure + tolerant: fills missing envelope fields, preserves the payload,
never raises. Offline, isolated home. Script-style."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-emit-envelope-")
import os, sys, tempfile, re

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-emit-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from _script_checks import record_script_check
from spendguard import emit

fails = []

e = emit.envelope({"kind": "batch", "provider": "openai", "cost": 1.5})
record_script_check(fails, "envelope stamps the version", e["v"] == emit.EVENT_V)
record_script_check(fails, "type defaults from the event's kind (no emitter change needed)", e["type"] == "batch")
record_script_check(fails, "id is a unique hex id", isinstance(e["id"], str) and re.fullmatch(r"[0-9a-f]{32}", e["id"]))
record_script_check(fails, "ts is a UTC ISO timestamp", isinstance(e["ts"], str) and e["ts"][:4].isdigit() and "T" in e["ts"])
record_script_check(fails, "payload preserved verbatim", e["provider"] == "openai" and e["cost"] == 1.5 and e["kind"] == "batch")

record_script_check(fails, "empty event → type 'event', still fully enveloped", (lambda x: x["v"] == emit.EVENT_V and x["type"] == "event" and "id" in x and "ts" in x)(emit.envelope({})))

# attribution context rides on EVERY event — the same conv/project the ledger records,
# so consumers (dashboards) can attach the event to the exact conversation that spent
record_script_check(fails, "envelope carries conv_id (ledger-consistent attribution)", isinstance(e.get("conv_id"), str) and len(e["conv_id"]) > 0)
record_script_check(fails, "envelope carries project (repo attribution)", isinstance(e.get("project"), str) and len(e["project"]) > 0)
record_script_check(fails, "explicit conv_id is respected (not overwritten)", emit.envelope({"conv_id": "given"})["conv_id"] == "given")
record_script_check(fails, "explicit type is respected (not overwritten by kind)", emit.envelope({"type": "savings", "kind": "batch"})["type"] == "savings")
record_script_check(fails, "unique ids across calls", emit.envelope({})["id"] != emit.envelope({})["id"])

# tolerant + never raises (observability must not break enforcement)
record_script_check(fails, "None → safe empty envelope, no raise", (lambda x: x["v"] == emit.EVENT_V and x["type"] == "event")(emit.envelope(None)))
unknown = emit.envelope({"future_field": {"x": 1}, "kind": "realtime"})
record_script_check(fails, "unknown future fields preserved (tolerant reader)", unknown["future_field"] == {"x": 1} and unknown["type"] == "realtime")

# emit() itself never raises even with a throwing callback
emit.on_event(lambda ev: (_ for _ in ()).throw(RuntimeError("boom")))
try:
    emit.emit({"kind": "batch", "cost": 0.1}); raised = False
except Exception:
    raised = True
record_script_check(fails, "emit() swallows a callback error (never breaks the gate)", raised is False)

print(("\n[FAIL] " if fails else "\n[OK] ") + f"emit_envelope: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
