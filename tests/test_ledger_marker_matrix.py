"""Which rows each cost aggregator counts — proved by ARITHMETIC, not by reading the SQL.

WHY. `charges` carries four kinds of row that are not ordinary workload spend:

    quarantined     an estimate the gate proved impossible (kept for forensics, never spend)
    reconciled      provider-truth backfill / reconstruction — MIRRORS another source
    true-down       negative corrections netting an estimate down to billed actuals
    meta            spendguard's own advisor spend, capped separately

Every reader must make a deliberate choice about each, and the RIGHT ANSWER DIFFERS: the SaaS push payload
must include reconciled rows; `gate_batch_cells` must exclude true-down because it is the INPUT to true-down
and netting twice would double-count. A blanket rule would be wrong. What is not allowed is an unconsidered
answer.

This bit twice. Quarantine was added to `spent_since` and `by_provider_day` and missed on `by_day` — which the
leak check reads, so the leak view kept counting an invented $54.51 — and on `by_dims`, the push payload,
which would have shipped it to the org dashboard. Both misses were "I fixed the readers I could think of".

HOW THIS TESTS IT. Not by grepping for a marker name — a query can mention one in a comment and not use it,
or exclude rows by some other mechanism, and neither would be visible to a scan. Instead each kind of row is
seeded with a DISTINCT power-of-two amount, so the total returned by any aggregator decomposes to exactly one
subset: the arithmetic says which rows it counted, whatever the SQL looks like.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ledger-marker-matrix-")
import os, sys, tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-matrix-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

import ast, inspect, pathlib, itertools, datetime
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch
from spendguard import budget
from spendguard import ledger as L


def _se_id_by_cost(cost):
    """The spend_events id of the row whose money equals `cost` (amounts are distinct in this fixture)."""
    return next(r["id"] for r in budget._ledger().query()
               if any(L.to_dec(r.get(c)) == L.to_dec(cost) for c in L.USD_COLS))


def _se_count_by_cost(cost):
    return sum(1 for r in budget._ledger().query()
               if any(L.to_dec(r.get(c)) == L.to_dec(cost) for c in L.USD_COLS))

failures = 0
def check(label, cond, extra=""):
    global failures
    ok = bool(cond)
    if not ok:
        failures += 1
    print(f"  [{'OK' if ok else 'FAIL'}] {label}{('  — ' + extra) if extra and not ok else ''}")


DAY = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
MATRIX_SEED_TIMESTAMP = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
# Distinct powers of two → any total decomposes to exactly ONE subset, so the sum itself reveals which rows
# an aggregator counted. True-down is negative because that is what a correction row really is.
AMOUNTS = {"plain": 1.0, "quarantined": 2.0, "reconciled": 4.0, "true_down": -8.0, "meta": 16.0}
UNPRICED_MODEL = "kimi-k3-unpriceable"     # a real call whose $ is unknown — recorded at 0, NEVER as "free"
UNKNOWN_BASIS_MODEL = "matrix-unknown-basis"
UNKNOWN_BASIS_VALUE = "wishful"
UNKNOWN_BASIS_COST = 0.5


def seed():
    from spendguard import calls as _calls                 # the two COUNTABLE rows (plain + true_down) carry a JOB tag
    #   (chain, via spendguard.context) so spent_by_job(<job>) has something to isolate; the non-countable rows
    #   (quarantined / reconciled / meta) carry none — proving spent_by_job counts the SAME kinds as spent_since
    #   (plain + true_down) AND only within its one chain.
    with _calls.context(chain="matrix-job"):
        budget.record_charge("anthropic", "test-model", "batch", AMOUNTS["plain"], project="p1")
    budget.record_charge("anthropic", "test-model", "batch", AMOUNTS["quarantined"], project="p1")
    # Target by ROWID. Seeding these in the same second is exactly the collision that made a ts-targeted
    # quarantine tag the plain row too — the failure this test found in the repair tool itself.
    rid = _se_id_by_cost(AMOUNTS["quarantined"])   # the spend_events id of the row to void
    budget.quarantine_charge(reason="seed: impossible estimate", row=rid)
    budget.record_charge("anthropic", budget._RECONCILED, "batch", AMOUNTS["reconciled"], project="p1")
    with _calls.context(chain="matrix-job"):
        budget.record_charge("anthropic", "test-model", "batch", AMOUNTS["true_down"], project="p1",
                      conv_id=budget._TRUE_DOWN_CONV)
    budget.record_charge("anthropic", "test-model", "meta", AMOUNTS["meta"], project="p1")
    budget.record_unpriced("moonshot", UNPRICED_MODEL, "realtime", in_tok=1200, out_tok=400, project="p1")


def _total(res):
    """Sum the money out of whatever shape an aggregator returns (float · {k: $} · {k: {'cost': $}} · [{...}])."""
    if isinstance(res, (int, float)):
        return float(res)
    if isinstance(res, dict):
        vals = list(res.values())
        if vals and isinstance(vals[0], dict):
            return sum(float(v.get("cost", 0)) for v in vals)
        return sum(float(v) for v in vals)
    if isinstance(res, list):
        return sum(float(r.get("cost", 0)) for r in res if isinstance(r, dict))
    return 0.0


def decompose(total):
    """Which seeded rows produced this total. Unique by construction; None if it cannot be explained (which is
    itself a finding — it means the aggregator returned money we did not put there)."""
    names = list(AMOUNTS)
    for r in range(len(names) + 1):
        for combo in itertools.combinations(names, r):
            if abs(sum(AMOUNTS[c] for c in combo) - total) < 1e-6:
                return set(combo)
    return None


# Make the collision explicit: wall-clock scheduling must not decide whether the
# ambiguity guard has two eligible rows to reject. Only the seed writer is frozen.
with patch.object(budget, "datetime", SimpleNamespace(
        datetime=SimpleNamespace(now=lambda timezone: MATRIX_SEED_TIMESTAMP), timezone=datetime.timezone)):
    seed()

# aggregator → the rows it SHOULD count, and why it differs from its neighbours.
MATRIX = {
    "spent_since":           ({"plain", "true_down"},   "headline workload; corrections net against estimates"),
    "spent_all_time":        ({"plain", "true_down"},   "all-time headline workload — same _COUNTABLE as spent_since, without a date filter"),
    "quarantined_since":     ({"quarantined"},          "it is ABOUT quarantined rows — it selects them"),
    "by_provider_day":       ({"plain", "true_down"},   "compared to provider truth: like-for-like (called with kind='batch')"),
    "reconciled_by_project": ({"reconciled"},           "selects the backfill rows by marker model"),
    "gate_by_project_day":   ({"plain", "true_down"},   "the gate-attributed side of the reconcile loop (kind='batch')"),
    "gate_batch_cells":      ({"plain"},                "INPUT to true_down — counting an existing correction would net twice"),
    "meta_spent_since":      ({"meta"},                 "spendguard's own spend, capped separately"),
    # by_day's default is "everything the ledger accounts for", backfill INCLUDED — the leak check depends on
    # that (excluding reconciled rows would re-flag a gap a previous reconcile already absorbed). Quarantine is
    # the one thing it must never count, which is exactly the miss that kept the leak view wrong.
    "by_day":                ({"plain", "true_down", "meta", "reconciled"},
                              "what the LEAK CHECK reads — accounted = gate-recorded + backfill"),
    "by_dims":               ({"plain", "reconciled", "true_down", "meta"}, "the SaaS PUSH payload — the org needs backfill, never quarantine"),
    "by_key":                ({"plain"},                "per-key workload spend"),
    # by_intent uses the SAME countable filter + money columns as spent_since (the receipt's API line), so it counts
    # exactly what the headline counts — that identity is its whole contract (`receipt --by-intent` must reconcile).
    "by_intent":             ({"plain", "true_down"},   "billed $ grouped by intent — reconciles with the headline"),
    # billed_by_model is the same countable set, grouped by provider:model — the LEDGER cost basis advise.ranked reads
    # (A3), so it must count exactly what spent_since counts (never the corpus's metered-equivalent fiction).
    "billed_by_model":       ({"plain", "true_down"},   "ledger billed $ per provider:model — advise's cost basis"),
    # by_basis answers "what KIND of number is this", so it must see labelled AND unlabelled workload rows —
    # everything except the three that are not workload spend at all.
    "by_basis":              ({"plain", "true_down"},   "the basis breakdown of the headline Actual $"),
    # spent_by_job is spent_since SCOPED TO ONE JOB tag (chain): the SAME _COUNTABLE kinds (plain+true_down), filtered
    # to the rows carrying that job's chain. It exists so a caller reads "my spend" for ONE run even when a CONCURRENT
    # run shares the intent — the collision that made an intent+since read over-count two jobs as one total. The seed
    # tags exactly the plain + true_down rows with chain='matrix-job' (CALLS below), so the same subset decomposes out.
    "spent_by_job":          ({"plain", "true_down"},   "one JOB's slice of the headline — same _COUNTABLE as spent_since, chain-filtered"),
}
# Called the way PRODUCTION calls them — a matrix that only holds for argument-less calls would prove nothing
# about the paths that actually run.
CALLS = {"spent_since": ("2000-01-01",), "quarantined_since": ("2000-01-01",),
         "meta_spent_since": ("2000-01-01",), "by_basis": ("2000-01-01",),
         "spent_by_job": ("matrix-job",)}   # the job tag the two countable rows are seeded under
# unpriced_since is deliberately NOT in the matrix: it counts CALLS, not dollars (the dollars are precisely
# what is unknown), so it is not a cost aggregator and the scan correctly does not find it.
KWARGS = {"by_provider_day": {"kind": "batch"}, "gate_by_project_day": {"kind": "batch"}}


# A SpendLedger method that returns a DOLLAR sum. budget is a facade over these now, so a $-aggregator is a
# budget function that CALLS one of them (detected structurally from the AST, not a substring scan).
_DOLLAR_PRIMITIVES = {"sum_by", "push_rollup_groups", "receipt_rollup_groups", "spent_dec", "meta_dec", "remote_dec", "est_value_dec", "subscription_dec",
                      "running_llm_total_dec"}
# sum_by also backs COUNT-only readers that total tokens/counts, not dollars, so the DOLLAR decomposition below
# does not apply to them: unpriced_since reads its 'n' (the dollars are precisely what is unknown there);
# input_cache_split totals the input-token cache axes (read/write shares) via sum_by's int_cols, reading no 'usd'.
# Both still respect the void+reconciled markers — sum_by ANDs _NOT_VOID by default so quarantined rows are
# excluded, and input_cache_split adds the reconciled exclusion. Adjudicated out of the matrix by name, once,
# rather than guessed per-run.
# This internal adapter exposes receipt estimate rows, rather than a standalone dollar total.
_COUNT_ONLY = {"unpriced_since", "input_cache_split", "_receipt_snapshot_rollup"}


def aggregators():
    """Every budget-hub function that SUMS DOLLARS out of spend_events. DISCOVERED from the AST — a function is a
    candidate if it CALLS a SpendLedger dollar primitive (_DOLLAR_PRIMITIVES); the count-only readers are removed
    by the adjudicated _COUNT_ONLY set. A new aggregator therefore appears here whether or not anyone remembered
    it. (Finding the functions is format-determined; what they COUNT is settled by arithmetic below.)

    The budget hub has been split into single-responsibility sibling modules (budget_true_down.py, …), so an
    aggregator may now live in a carved sibling rather than budget.py. Discovery scans budget.py AND every
    budget*.py beside it; the dollar-primitive filter naturally admits only the summing READERS, so writer-only
    siblings (budget_unpriced.py, budget_quarantine.py) contribute nothing and need no exclusion."""
    hub_dir = pathlib.Path(inspect.getfile(budget)).parent
    found = set()
    for source_path in sorted(hub_dir.glob("budget*.py")):
        tree = ast.parse(source_path.read_text())
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and any(
                    isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr in _DOLLAR_PRIMITIVES
                    for c in ast.walk(node)):
                found.add(node.name)
    return found - _COUNT_ONLY


found = aggregators()
print("-- every money aggregator is accounted for in the reviewed matrix --")
check("the scan found the aggregators", len(found) >= 8, str(len(found)))
missing = sorted(set(found) - set(MATRIX))
check("no aggregator is missing from the matrix (add new ones deliberately)", not missing, f"unreviewed: {missing}")
gone = sorted(set(MATRIX) - set(found))
check("no matrix entry names a function that no longer sums money", not gone, f"stale: {gone}")

print("-- what each one COUNTS, proved by decomposing its total --")
for name, (want, why) in sorted(MATRIX.items()):
    fn = getattr(budget, name, None)
    if fn is None:
        check(f"{name} exists", False)
        continue
    try:
        got = decompose(_total(fn(*CALLS.get(name, ()), **KWARGS.get(name, {}))))
    except Exception as e:
        check(f"{name}() executes", False, f"{type(e).__name__}: {e}")
        continue
    check(f"{name} counts {sorted(want)} — {why}", got == want, f"actually counted {sorted(got) if got else got}")

print("-- the repair tool cannot tag rows it was not aimed at --")
# Found by this very test: charges.ts has SECOND granularity, and seeding two rows in one second made a
# ts-targeted quarantine tag both. Six charges share a second in the real ledger.
_tsc = Counter(r["ts_utc"] for r in budget._ledger().query() if r.get("status") != "void")
shared_ts = next(((t,) for t, k in _tsc.items() if k > 1), None)
if shared_ts:
    try:
        budget.quarantine_charge(ts=shared_ts[0], reason="should refuse")
        refused = False
    except ValueError as e:
        refused, why = True, str(e)
    check("an ambiguous timestamp is REFUSED, not applied to every row", refused)
    check("…and the message lists the candidates and how to disambiguate",
          refused and "--row" in why and "row " in why)
else:
    check("the seed supplies an ambiguous non-void timestamp", False)

print("-- UNPRICED: a model with no price is real usage, not free usage --")
# The reported leak: no price for kimi-k3 → the call recorded at $0, and a $0 in the ledger is a claim that
# the work cost nothing. It is now marked, kept out of every total, and named on the receipt with its fix.
up = budget.unpriced_since("2000-01-01")
check("the unpriced call is recorded, with its model", any(r["model"] == UNPRICED_MODEL for r in up))
check("it is NOT in the spend total (a $0 there would read as free)",
      decompose(_total(budget.spent_since("2000-01-01"))) == {"plain", "true_down"})
check("nor in the SaaS push payload", all(row["model"] != UNPRICED_MODEL for row in budget.by_dims()))
from spendguard import receipt as _r0
_ul = "\n".join(_r0._unpriced_lines())
check("the receipt names it and says it is NOT in the total", UNPRICED_MODEL in _ul and "NOT IN THE TOTAL" in _ul)
check("…and gives the exact command that fixes it", "spendguard price" in _ul and "--source" in _ul)
from spendguard import pricing as _p0
try:
    _p0.set_price(UNPRICED_MODEL, "moonshot", 1.0, 2.0, source="")
    _refused = False
except ValueError:
    _refused = True
check("a price without PROVENANCE is refused (we never invent one)", _refused)
try:
    _p0.set_price(UNPRICED_MODEL, "moonshot", 0, 0, source="an invoice")
    _z = False
except ValueError:
    _z = True
check("a ZERO rate is refused — that is what makes spend record as free", _z)

print("-- BASIS: every number says what KIND of number it is --")
# "the receipt reads as $12,000" was a basis problem: a max_tokens CEILING and a provider bill were summed
# into one figure with nothing saying which was which. The writer always knows; the reader never can.
budget.record_charge("anthropic", "test-model", "batch", 32.0, project="p1", basis=budget.BASIS_ESTIMATE)
budget.record_charge("anthropic", "test-model", "realtime", 64.0, project="p1", basis=budget.BASIS_BILLED)
bb = budget.by_basis("2000-01-01")
check("an estimate is labelled as one", abs(bb.get("estimate", {}).get("cost", 0) - 32.0) < 1e-6)
check("provider-reported usage is labelled billed", abs(bb.get("billed", {}).get("cost", 0) - 64.0) < 1e-6)
# The unlabelled bucket here nets NEGATIVE (a true-down correction is also unlabelled) — which is exactly why
# the assertion is about the bucket EXISTING, not about its sign.
check("rows written before basis existed read as UNLABELLED, not folded into billed",
      "" in bb and abs(bb.get("billed", {}).get("cost", 0) - 64.0) < 1e-6, str(sorted(bb)))
# An unsupported basis does not discard real spend: charge_to_event preserves the charge as unlabelled.
budget.record_charge("anthropic", UNKNOWN_BASIS_MODEL, "batch", UNKNOWN_BASIS_COST,
                     project="p1", basis=UNKNOWN_BASIS_VALUE)
unknown_basis_rows = [row for row in budget._ledger().query() if row["model"] == UNKNOWN_BASIS_MODEL]
check("an unknown basis preserves its charge as unlabelled",
      len(unknown_basis_rows) == 1 and unknown_basis_rows[0]["cost_basis"] == ""
      and _total(budget.by_basis("2000-01-01").get(UNKNOWN_BASIS_VALUE, {})) == 0
      and any(L.to_dec(unknown_basis_rows[0].get(column)) == L.to_dec(UNKNOWN_BASIS_COST)
              for column in L.USD_COLS))
check("quarantined rows never appear under any basis",
      not any(abs(v["cost"] - AMOUNTS["quarantined"]) < 1e-6 for v in bb.values()))
from spendguard import receipt as _rcpt
line = "\n".join(_rcpt._basis_line())
check("the receipt states the basis breakdown", "basis of the Actual $" in line, line)
check("…naming estimate and billed separately", "estimate" in line and "billed" in line, line)

print("-- the invariant behind the whole matrix --")
q_counted = [n for n, (w, _) in MATRIX.items() if "quarantined" in w and n != "quarantined_since"]
check("NOTHING except quarantined_since counts a quarantined row", not q_counted, str(q_counted))
check("a quarantined row is still IN the ledger (excluded ≠ deleted)",
      _se_count_by_cost(AMOUNTS["quarantined"]) == 1)

print(f"\n{'[FAIL]' if failures else 'OK'} test_ledger_marker_matrix: {failures} failure(s)")
sys.exit(1 if failures else 0)
