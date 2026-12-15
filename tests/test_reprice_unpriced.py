"""GUARD — budget.reprice_unpriced retroactively PRICES 'unpriced' ledger rows once a rate resolves, through the
ledger's OWN audited update()/adjust() (never raw SQL). An 'unpriced' row is a forensic marker: the call happened
(tokens real) but its $ was unknown, so it stays OUT of every total and shows in the 'cannot price' view. When the
model becomes priceable it must FOLD INTO the total AND drop out of that view; a row STILL unpriceable is LEFT
unpriced — never a guessed number. Dry-run changes nothing.

Hermetic: isolated home, a model priced in-test vs one left unpriceable; no network, no real ledger."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reprice-unpriced-")
import os
import sys
import tempfile

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-reprice-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from _script_checks import record_script_check
from spendguard import budget, pricing   # noqa: E402

fails = []



PRICED = "zzz-reprice-priceable"      # we give this one a rate mid-test
UNPRICED = "zzz-reprice-no-price"     # this one stays unpriceable → must be left alone


def _unpriced_models():
    return {r["model"] for r in budget.unpriced_since("1970-01-01")}


# both recorded UNPRICED (real tokens, unknown $)
budget.record_unpriced("zai", PRICED, "realtime", in_tok=1_000_000, out_tok=1_000_000)
budget.record_unpriced("zai", UNPRICED, "realtime", in_tok=500_000, out_tok=0)
record_script_check(fails, "both models start in the cannot-price view", {PRICED, UNPRICED} <= _unpriced_models())

# Deterministic pricing (hermetic — no dependence on the synced price table): PRICED resolves to $1/1M in + $2/1M
# out; UNPRICED raises like a genuinely-unpriceable model. reprice_unpriced re-imports pricing, so it sees these.
def repricing_realtime_cost_oracle(m, in_t, out_t=0, provider=None, **k):
    if m == PRICED:
        return in_t / 1e6 * 1.0 + out_t / 1e6 * 2.0
    raise KeyError(m)


def repricing_rate_table_oracle(m, provider=None):
    if m == PRICED:
        return {"in_": 1.0, "out": 2.0}
    raise KeyError(m)


pricing.realtime_cost = repricing_realtime_cost_oracle
pricing.price = repricing_rate_table_oracle

print("\n-- DRY-RUN plans the reprice but changes nothing --")
plan = budget.reprice_unpriced(PRICED, apply=False)
upd = [p for p in plan if p["method"] == "update"]
record_script_check(fails, "dry-run plans exactly one in-place update for the now-priceable model", len(upd) == 1)
record_script_check(fails, "priced at the CATALOG rate: 1M in @ $1 + 1M out @ $2 = $3.00", upd and abs(upd[0]["cost"] - 3.0) < 1e-6)
record_script_check(fails, "dry-run did NOT touch the ledger (still unpriced)", PRICED in _unpriced_models())
_eid = upd[0]["id"] if upd else None
record_script_check(fails, "unpriced event retains its known realtime kind", budget._ledger().get(_eid).get("cost_type") == "realtime")

print("\n-- APPLY: the now-priceable rows fold in; the still-unpriceable one is left alone --")
budget.reprice_unpriced(PRICED, apply=True)
row = budget._ledger().get(_eid) or {}
record_script_check(fails, "the row is now cost_basis='estimate' with the money booked (folds into the total)",
   row.get("cost_basis") == "estimate" and float(row.get("realtime_usd") or 0) > 0)
record_script_check(fails, "the priceable model DROPS OUT of the cannot-price view", PRICED not in _unpriced_models())
record_script_check(fails, "the still-unpriceable model is LEFT unpriced (never a guessed number)", UNPRICED in _unpriced_models())

from spendguard.ledger_writer import run_ledger_write
from spendguard.manage.admission.budget_cost_kind_repair import repair_untyped_cost_kinds

run_ledger_write(lambda: budget._ledger().update(_eid, {"cost_type": None}, actor="test", reason="legacy fixture"))
from spendguard.reconcile_estimate_stage import stage_reconcile_estimate_cells
batch_model = "legacy-batch-fixture"
unknown_batch_model = "unknown-batch-fixture"
budget.record_unpriced("zai", unknown_batch_model, "batch", in_tok=1, out_tok=1)
unknown_id = budget._ledger().query(where={"model": unknown_batch_model})[0]["id"]
run_ledger_write(lambda: budget._ledger().update(unknown_id, {"batch_id": "batch-fixture"}, actor="test", reason="fixture"))
def seed_legacy_batch_fixture():
    led = budget._ledger()
    eid = led.record_event({"provider": "zai", "model": batch_model, "kind": "batch", "usd": "2", "source": "test"})
    led.update(eid, {"cost_type": None}, actor="test", reason="legacy fixture")
run_ledger_write(seed_legacy_batch_fixture)
with stage_reconcile_estimate_cells("1970-01-01", budget._TRUE_DOWN_CONV, lambda value: value) as (stage, gaps):
    staged_models = {row[0] for row in stage.execute("SELECT model FROM cells")}
    record_script_check(fails, "legacy realtime amount is excluded from batch estimates", PRICED not in staged_models)
    cells = dict(stage.execute("SELECT model,amount FROM cells WHERE model IN (?,?)", (batch_model, unknown_batch_model)))
    record_script_check(fails, "legacy batch amount remains staged", cells.get(batch_model) == "2")
    record_script_check(fails, "genuinely unpriced batch remains unknown", unknown_batch_model in cells and cells[unknown_batch_model] is None)

# Run the same fixture through the exact pre-fix selection predicate.
from spendguard.analyze.reconciliation import reconcile_estimate_stage as stage_module
fixed_sql = stage_module.RECONCILE_ESTIMATE_STREAM_SQL
stage_module.RECONCILE_ESTIMATE_STREAM_SQL = fixed_sql.replace(
    "batch_usd IS NOT NULL OR cost_type=? OR (cost_type IS NULL AND NOT (realtime_usd IS NOT NULL AND batch_usd IS NULL AND batch_id IS NULL))",
    "batch_usd IS NOT NULL OR cost_type IS NULL OR cost_type=?")
with stage_reconcile_estimate_cells("1970-01-01", budget._TRUE_DOWN_CONV, lambda value: value) as (stage, gaps):
    old_cell = stage.execute("SELECT amount FROM cells WHERE model=?", (PRICED,)).fetchone()
    record_script_check(fails, "pre-fix SQL reproduces the false incomplete realtime estimate", old_cell == (None,))
stage_module.RECONCILE_ESTIMATE_STREAM_SQL = fixed_sql

legacy = budget._ledger().get(_eid)
repairs = repair_untyped_cost_kinds(model=PRICED)
record_script_check(fails, "repair dry-run identifies realtime without mutation",
                    len(repairs) == 1 and repairs[0]["kind"] == "realtime"
                    and budget._ledger().get(_eid)["revision"] == legacy["revision"])
from spendguard.interface.cli import cli_core_reprice
from spendguard import config
import sqlite3
from pathlib import Path
with sqlite3.connect(config.db_path()) as db:
    audit_before = db.execute("SELECT count(*) FROM spend_audit WHERE event_id=? AND field=?", (_eid, "cost_type")).fetchone()[0]
cli_core_reprice(["--model", PRICED], "reprice", [])
record_script_check(fails, "CLI dry-run leaves revision unchanged", budget._ledger().get(_eid)["revision"] == legacy["revision"])
cli_core_reprice(["--model", PRICED, "--apply"], "reprice", [])
with sqlite3.connect(config.db_path()) as db:
    audit_after = db.execute("SELECT count(*) FROM spend_audit WHERE event_id=? AND field=?", (_eid, "cost_type")).fetchone()[0]
record_script_check(fails, "CLI apply writes audit and snapshot", audit_after == audit_before + 1 and bool(list(Path(config.db_path()).parent.glob(Path(config.db_path()).name + ".bak_reprice_*"))))
repaired = budget._ledger().get(_eid)
record_script_check(fails, "repair is audited and preserves the amount",
                    repaired["cost_type"] == "realtime" and repaired["realtime_usd"] == legacy["realtime_usd"]
                    and repaired["revision"] == legacy["revision"] + 1
                    and all(repaired.get(k) == legacy.get(k) for k in ("realtime_usd", "batch_usd", "sub_usd", "infra_usd")))

# A real-size history must not be read as the repair candidate set.
from spendguard.store.spend_search.ledger_read_contracts import LedgerReadTooLarge
large_model = "legacy-large-history"
large_count = config.LEDGER_READ_ROW_CAP + 1
with sqlite3.connect(config.db_path()) as db:
    db.executemany("INSERT INTO spend_events (id, model, cost_type, realtime_usd) VALUES (?, ?, ?, ?)",
                   ((f"typed-{i}", large_model, "realtime", "1") for i in range(large_count)))
    db.executemany("INSERT INTO spend_events (id, model, cost_type, realtime_usd) VALUES (?, ?, NULL, ?)",
                   ((f"untyped-{i}", large_model, "1") for i in range(2)))
try:
    budget._ledger().query(where={"model": large_model})
except LedgerReadTooLarge:
    old_selection_refused = True
else:
    old_selection_refused = False
record_script_check(fails, "pre-fix whole-model selection refuses at the row cap", old_selection_refused)
large_plan = repair_untyped_cost_kinds(model=large_model)
record_script_check(fails, "large history plans only untyped candidates", {p["id"] for p in large_plan} == {"untyped-0", "untyped-1"})
repair_untyped_cost_kinds(model=large_model, apply=True)
record_script_check(fails, "large history apply audits both repairs", all(
    budget._ledger().get(p["id"])["cost_type"] == "realtime" and budget._ledger().history(p["id"])
    for p in large_plan))
# Force multiple pages without changing the ledger's fail-loud query cap.
from spendguard.store.spend_search import ledger_read as ledger_read_module
original_page_size = ledger_read_module.DEFAULT_LEDGER_READ_ROW_CAP
ledger_read_module.DEFAULT_LEDGER_READ_ROW_CAP = 1
try:
    with sqlite3.connect(config.db_path()) as db:
        db.execute("UPDATE spend_events SET cost_type=NULL WHERE model=? AND id LIKE ?", (large_model, "untyped-%"))
    record_script_check(fails, "candidate scan reads every page", len(repair_untyped_cost_kinds(model=large_model)) == 2)
finally:
    ledger_read_module.DEFAULT_LEDGER_READ_ROW_CAP = original_page_size

print(f"\n{'[FAIL]' if fails else 'OK'} test_reprice_unpriced: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
