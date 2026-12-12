"""charges → spend_events migration — the never-lose-a-dollar guard.

Seeds the legacy `charges` ledger with the tricky cases (zero-cost, a duplicate-cost PAIR that must both survive,
a reconciliation MARKER row, a meta row) and asserts the migration into spend_events is:
  • Σ-CONSERVING — every charge dollar lands, exactly (integer micros, delta 0),
  • IDEMPOTENT — re-running books nothing new (dedup by source rowid; no double-count),
  • FAITHFUL — meta stays is_meta, the marker row is reconciled, attribution maps repo→org (lmm→healiom),
  • AUDITED — the hash-chained spend_audit verifies.

Offline, isolated home, zero spend.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-charges-migration-")
import hashlib
import os, sys, tempfile
from decimal import Decimal

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-mig-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from _script_checks import record_script_check  # noqa: E402

from spendguard import budget, config, conv, migrate_charges
from spendguard import ledger as L

fails = []
# isolated home has no taxonomy/transcripts → pin the repo→org map + make resolve hermetic (no real transcript reads)
conv._conversation_prior_index = lambda: {"lmm": ("healiom", "lmm"), "manga2anime": ("ensight", "manga2anime"),
                             "llm-spendguard": ("ensight", "llm-spendguard")}
conv.segments = lambda *a, **k: []
conv._seg_get_all = lambda: {}

db = budget._ledger_db()
# charges is the RETIRED source table — budget no longer creates it (the money-of-record is spend_events), so
# this migration test creates its own fixture to exercise the one-time migrate_charges bridge.
db.execute("CREATE TABLE IF NOT EXISTS charges (ts TEXT, day TEXT, provider TEXT, model TEXT, kind TEXT, "
           "cost REAL, project TEXT DEFAULT '', conv_id TEXT DEFAULT '', key_fp TEXT DEFAULT '', "
           "basis TEXT DEFAULT '', intent TEXT DEFAULT '', actor TEXT DEFAULT '')")
db.commit()
def ins(ts, provider, model, kind, cost, project, conv_id="c1"):
    db.execute("INSERT INTO charges (ts,day,provider,model,kind,cost,project,conv_id) VALUES (?,?,?,?,?,?,?,?)",
               (ts, ts[:10], provider, model, kind, cost, project, conv_id))

ins("2026-06-01T10:00:00+00:00", "openai", "gpt-5.5", "realtime", 1.50, "lmm")
ins("2026-06-01T11:00:00+00:00", "anthropic", "claude-haiku-4-5", "batch", 2.00, "manga2anime")
ins("2026-06-01T12:00:00+00:00", "anthropic", "claude-opus-4-8", "meta", 0.25, "llm-spendguard")   # spendguard's own meta
ins("2026-06-02T00:00:00+00:00", "openai", "(provider-batch)", "batch", 10.00, "lmm")   # reconciliation MARKER
ins("2026-06-03T09:00:00+00:00", "openai", "gpt-5.5", "realtime", 0.75, "lmm")           # dup-cost pair A
ins("2026-06-03T09:00:00+00:00", "openai", "gpt-5.5", "realtime", 0.75, "lmm")           # dup-cost pair B (diff rowid)
ins("2026-06-03T10:00:00+00:00", "openai", "gpt-5.5", "realtime", 0.00, "lmm")           # zero → skipped
db.commit()
SRC_TOTAL = 1.50 + 2.00 + 0.25 + 10.00 + 0.75 + 0.75                                      # 15.25

led = L.SpendLedger()
st = migrate_charges.to_spend_events(led=led)
record_script_check(fails, "Σ conserved — delta 0 (no dollar lost/added)", abs(st["delta_usd"]) < 1e-6)
record_script_check(fails, "migrated 6 nonzero rows, skipped the 1 zero", st["migrated"] == 6 and st["skipped_zero"] == 1)
record_script_check(fails, "dst total == src total == 15.25", abs(st["dst_total_usd"] - SRC_TOTAL) < 1e-6 and abs(st["src_total_usd"] - SRC_TOTAL) < 1e-6)

rows = led.query(where={"source": "migrate:charges"})
record_script_check(fails, "duplicate-cost pair BOTH survived (rowid dedup, not value dedup)",
   len([r for r in rows if L.to_dec(r["realtime_usd"]) == Decimal("0.75")]) == 2)
metas = [r for r in rows if r.get("is_meta")]
record_script_check(fails, "meta row flagged is_meta + booked as realtime $", len(metas) == 1 and L.to_dec(metas[0]["realtime_usd"]) == Decimal("0.25"))
recon = [r for r in rows if r.get("reconciled")]
record_script_check(fails, "marker row → reconciled + status=reconciled + batch $", len(recon) == 1
   and recon[0]["status"] == "reconciled" and L.to_dec(recon[0]["batch_usd"]) == Decimal("10"))
record_script_check(fails, "attribution lmm → org healiom", any(r["org"] == "healiom" and r["project_primary"] == "lmm" for r in rows))
record_script_check(fails, "attribution manga2anime → org ensight", any(r["org"] == "ensight" and L.to_dec(r["batch_usd"]) == Decimal("2") for r in rows))

# idempotency: a SECOND migration (fresh ledger handle, same db) must book NOTHING new
st2 = migrate_charges.to_spend_events(led=L.SpendLedger())
rows2 = L.SpendLedger().query(where={"source": "migrate:charges"})
record_script_check(fails, "idempotent — re-run leaves 6 rows + same $ (dedup, no double-count)",
   len(rows2) == 6 and abs(st2["dst_total_usd"] - SRC_TOTAL) < 1e-6)

ok, bad = led.verify_audit_chain()
record_script_check(fails, "spend_audit hash chain intact after bulk migration", ok)

# An empty retired source cannot justify replacing a populated money ledger or copying it.
db.execute("DELETE FROM charges")
db.commit()
_events_before_empty_cutover = led.query()
db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
with open(config.db_path(), "rb") as _empty_cutover_file:
    _empty_cutover_hash_before = hashlib.file_digest(_empty_cutover_file, "sha256").digest()
_original_cutover_snapshot = budget.snapshot_once
_empty_cutover_snapshots = []
budget.snapshot_once = lambda reason: _empty_cutover_snapshots.append(reason)
try:
    _empty_cutover_result = migrate_charges.run_cutover()
finally:
    budget.snapshot_once = _original_cutover_snapshot
record_script_check(fails, "empty charges skips cutover and snapshot",
                    _empty_cutover_result.get("already_cutover") is False and not _empty_cutover_snapshots)
record_script_check(fails, "empty charges preserves every existing event",
                    L.SpendLedger().query() == _events_before_empty_cutover)
with open(config.db_path(), "rb") as _empty_cutover_file:
    _empty_cutover_hash_after = hashlib.file_digest(_empty_cutover_file, "sha256").digest()
record_script_check(fails, "empty charges leaves ledger file byte-identical",
                    _empty_cutover_hash_after == _empty_cutover_hash_before)


# ── AND once the cutover is COMPLETE (charges dropped), the migration REFUSES — it must never touch the live
# ledger. The old path would snapshot, RENAME the live spend_events aside, create an empty one, then crash on the
# missing `charges` — emptying the money-of-record. This proves it no-ops instead of running that gauntlet.
def _raises_valueerror(fn):
    try:
        fn()
        return False
    except ValueError:
        return True
    except Exception:
        return False

_before = L.SpendLedger().count_events()
db.execute("DROP TABLE charges")                                      # simulate the completed, dropped cutover
db.commit()
_st3 = migrate_charges.run_cutover()
_names_after = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
record_script_check(fails, "run_cutover REFUSES cleanly when charges is gone (already_cutover)", _st3.get("already_cutover") is True)
record_script_check(fails, "...created NO spend_events_precutover (did NOT rename the live ledger aside)",
   "spend_events_precutover" not in _names_after)
record_script_check(fails, "...spend_events untouched — same row count, still the sole ledger",
   "spend_events" in _names_after and L.SpendLedger().count_events() == _before)
record_script_check(fails, "...a DIRECT to_spend_events() call raises a CLEAR error, not a raw no-such-table crash",
   _raises_valueerror(lambda: migrate_charges.to_spend_events(led=L.SpendLedger())))

print(("[OK]" if not fails else "[FAIL]") + " charges-migration: %d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
