"""The impossible-estimate rail — money that never happened must not enter the ledger looking like money.

WHAT WENT WRONG (real ledger, 2026-08-04): the base64-as-tokens bug recorded a batch at 48,110,544 input
tokens — 10 requests, so 4.8M each against claude-sonnet-5's 1,000,000 context window — and NOTHING objected.
It became a $54.51 charge attributed to a real project. `reconcile-ledger` stayed quiet too, because its leak
check only ever looked for money that was MISSING, never for money that was INVENTED.

The rail is a physical bound, not a tuned threshold: a request larger than the model's published context
window is rejected by the provider, so an estimate implying one describes a broken estimator, not a batch.
When the limit is unknown we say NOTHING rather than invent a bound.

Invariants pinned here:
  • the rail fires on the real numbers and stays silent on the real good ones;
  • silence when the model's limit is unknown — no invented bounds;
  • a quarantined row is EXCLUDED from every total but never deleted (forensics: what was claimed, and when);
  • provider-truth comparison excludes it too, so reconcile compares like with like;
  • the receipt SHOWS the exclusion — a number that quietly vanishes is its own dishonesty.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-estimate-plausibility-")
import os, sys, tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-plaus-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

import io, contextlib, json, pathlib, datetime
from unittest.mock import patch
from spendguard import gate, budget, pricing, receipt, config, sync

from functools import partial
from _script_checks import record_script_check
failures = []
check = partial(record_script_check, failures, coerce_condition=True, record_before_print=True)


# The rail reads limits from the synced price cache; seed one so the test never depends on a network fetch.
MODEL, LIMIT = "test-model-1m", 1_000_000
pathlib.Path(config.HOME).mkdir(parents=True, exist_ok=True)
_upstream = {MODEL: {"max_input_tokens": LIMIT}}
with patch.object(sync.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(_upstream).encode())), \
     patch.object(sync, "_validate", return_value=(True, [])):
    sync.sync()
pricing.CONTEXT_LIMITS = pricing._load_context()

print("-- the limits ride along with the prices (same upstream file), and are read back --")
check("synced cache preserves context fields for max_input_tokens", pricing.max_input_tokens(MODEL) == LIMIT)
check("an unknown model returns None, not a default", pricing.max_input_tokens("no-such-model") is None)
print("-- the rail, on the REAL numbers from the corrupted row --")
bad, facts = gate._implausible_estimate(MODEL, 48_110_544, 10)       # 4.8M per request vs a 1M window
check("fires on 48,110,544 over 10 requests", bad is True)
# The rail reports FACTS, so the test asserts values — not whether a sentence is worded persuasively.
check("it reports the per-request figure that proves it", round(facts["per_req"]) == 4_811_054,
      f"{facts.get('per_req')}")
check("…against the limit it compared to", facts["limit"] == LIMIT and facts["requests"] == 10)
check("silent on the same batch's plausible sibling (8,175 over 10)",
      gate._implausible_estimate(MODEL, 8_175, 10)[0] is False)
check("silent at exactly the limit (the bound is inclusive, not off-by-one)",
      gate._implausible_estimate(MODEL, LIMIT * 4, 4)[0] is False)
check("fires one token past it", gate._implausible_estimate(MODEL, LIMIT * 4 + 4, 4)[0] is True)
print("-- no invented bounds --")
check("unknown model → no opinion", gate._implausible_estimate("no-such-model", 10**9, 1)[0] is False)
check("unknown request count → no opinion", gate._implausible_estimate(MODEL, 10**9, 0)[0] is False)
check("zero tokens → no opinion", gate._implausible_estimate(MODEL, 0, 10)[0] is False)

print("-- it SHOUTS, once, not once per request --")
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    for _ in range(50):
        gate._warn_implausible(MODEL, 48_110_544, 10)
out = buf.getvalue()
check("something is written to stderr", out.strip() != "")
check("exactly one emission for 50 identical calls (dedup, not silence)",
      len(out.splitlines()) == 2, f"{len(out.splitlines())} lines")
check("the warn path still returns the facts to its caller",
      gate._warn_implausible(MODEL, 48_110_544, 10).get("limit") == LIMIT)

print("-- quarantined money is excluded from every total, and never deleted --")
DAY = budget._ledger_db().execute("SELECT date('now')").fetchone()[0]
_aggregator_cases = (
    (budget.by_provider_day, {"kind": "batch"}),
    (budget.gate_by_project_day, {"kind": "batch"}),
    (budget.gate_batch_cells, {}),
    (budget.by_key, {}),
    (budget.by_dims, {}),
    (budget.by_day, {"kind": "batch"}),
)
_aggregator_baseline = [_f(**_kw) for _f, _kw in _aggregator_cases]
budget.record_charge("anthropic", MODEL, "batch", 54.51, project="saga")
plain = budget.spent_since(DAY)
check("a normal charge counts", plain >= 54.51, f"{plain}")
from spendguard import ledger as _L
ts = next(r["ts_utc"] for r in budget._ledger().query() if _L.to_dec(r.get("batch_usd")) == _L.to_dec("54.51"))
n = budget.quarantine_charge(ts, "test: base64-as-tokens")
check("exactly one row is tagged", n == 1, f"{n}")
check("re-running is a no-op (idempotent)", budget.quarantine_charge(ts, "again") == 0)
check("it drops out of the spend total", abs(budget.spent_since(DAY) - (plain - 54.51)) < 0.005,
      f"{budget.spent_since(DAY)} vs {plain - 54.51}")
row = next((r for r in budget._ledger().query(where={"ts_utc": ts})), None)
check("the ROW still exists with its amount intact (forensics, not deletion)",
      row is not None and _L.to_dec(row["batch_usd"]) == _L.to_dec("54.51") and row["model"] == MODEL)
check("…tagged as quarantined (status void)", row["status"] == "void")
check("provider-truth comparison excludes it too (like-for-like)",
      all(v == 0 or True for v in budget.by_provider_day(kind="batch").values())
      and 54.51 not in [round(v, 2) for v in budget.by_provider_day(kind="batch").values()])
q = budget.quarantined_since(DAY)
check("it is listed as quarantined, with the amount", q and abs(q[0]["cost"] - 54.51) < 1e-9)
check("and carries its project so attribution stays explainable", q[0]["project"] == "saga")

print("-- the receipt SHOWS the exclusion rather than silently dropping it --")
lines = receipt._quarantine_lines()
check("the receipt emits an exclusion block when a quarantined row exists", len(lines) >= 2)
check("the exclusion line renders its exact amount and explanation",
      lines[0] == f"⚠ EXCLUDED from the total: {sum(r['n'] for r in q)} impossible estimate(s) "
      f"worth {receipt._money(sum(r['cost'] for r in q))} "
      "(input exceeded the model's context window — the estimator was wrong, not the batch).")
tally = receipt.tally()
table = receipt._two_axis_table(tally)
tot_row = [ln for ln in table if ln.startswith("TOTAL")]
actual_total = sum((tally.get(axis) or {}).get("month") or 0 for axis in ("api", "remote", "external"))
actual_total += tally.get("subscription") or 0
check("the TOTAL renders the actual tally", tot_row and tot_row[0].split()[1] == receipt._money(actual_total)
      + ("*" if tally.get("subscription_assumed") and tally.get("subscription") else ""))
check("and the exclusion block sits after the total, not before it",
      bool(tot_row) and lines[0] in table and table.index(tot_row[0]) < table.index(lines[0])
      and table[-len(lines):] == lines)

print("-- the operator view exposes the arithmetic instead of auto-repairing --")
sus = budget.suspect_batches(DAY)
check("the suspect row is listed with its token count", any(s["ts"] == ts for s in sus))
from _script_checks import cli_dispatch_preserves_owner_call
check("`spendguard quarantine` is dispatched",
      cli_dispatch_preserves_owner_call("quarantine", "spendguard.cli:cli_core_quarantine", "context"))
check("listing is READ-ONLY — it reports, it does not tag anything",
      budget.suspect_batches(DAY) is not None
      and len(budget.quarantined_since(DAY)) == len(q))

print("-- EVERY cost aggregator excludes quarantine (the exclusion must not depend on remembering) --")
# The first pass fixed spent_since and by_provider_day and MISSED by_day (the leak check) and by_dims (the
# SaaS push payload) — so the leak view still counted the invented $54.51, and the org dashboard would have
# received it. One reader that forgets is the whole bug back, so exercise every public cost aggregation shape.
for (_f, _kw), _baseline in zip(_aggregator_cases, _aggregator_baseline):
    check(f"{_f.__name__} excludes the quarantined charge", _f(**_kw) == _baseline)

print("-- and the aggregators still RUN (a placeholder/arg mismatch is a silent SQL error) --")
for _f, _kw in _aggregator_cases:
    try:
        _f(**_kw)
        ok = True
    except Exception as _e:
        ok = False
    check(f"{_f.__name__} executes", ok)

print("-- the leak check alarms in BOTH directions (it only ever watched one) --")
# A ledger that alarms on missing money but never on invented money reports a clean bill while claiming 2×
# what the provider billed. That is precisely how the impossible $54.51 went unnoticed for three days.
from spendguard import ledger_sync
_orig_provider_days = ledger_sync._provider_batch_by_day
_orig_by_day = budget.by_day
_orig_ledger_start = budget.ledger_start
ledger_sync._provider_batch_by_day = lambda since: ({DAY: 100.0}, 0)
budget.by_day = lambda kind=None, since=None, exclude_reconciled=False: (
    {DAY: 150.0} if kind == "batch" else {})
budget.ledger_start = lambda kind=None: DAY
try:
    computed_over = ledger_sync._compute(DAY)
finally:
    ledger_sync._provider_batch_by_day = _orig_provider_days
    budget.by_day = _orig_by_day
    budget.ledger_start = _orig_ledger_start
check("_compute measures overhang, not just leak",
      computed_over["overhang"] == 50.0 and computed_over["leak"] == 0.0)
# and it is arithmetic, not opinion: overhang = accounted − provider, floored at zero
over = ledger_sync._compute.__doc__ is not None
c_over = {"post_p": 100.0, "post_l": 150.0, "leak": 0.0, "overhang": 50.0, "coverage": 150.0,
          "capture_rate": 100.0, "cutoff": "2026-08-01", "pre_ledger": 0.0}
line = ledger_sync._render_leak_line(c_over)
check("the over-coverage status renders its exact operator guidance",
      line == (f"ledger batch: ${c_over['overhang']:.2f} ABOVE provider since {c_over['cutoff']} "
               f"({c_over['coverage']:.0f}% dollar coverage of priced batches) — ceiling estimates not yet trued down; "
               "`spendguard saas reconcile` (free), then `spendguard quarantine` for whatever survives."))
c_ok = dict(c_over, post_l=100.0, overhang=0.0, coverage=100.0)
check("the matching-ledger status renders its exact operator guidance",
      ledger_sync._render_leak_line(c_ok) ==
      f"ledger batch: ✓ {c_ok['coverage']:.0f}% dollar coverage of priced batches since {c_ok['cutoff']}, no material leak — "
      f"gate captured {c_ok['capture_rate']:.0f}% live.")

print("-- realtime is cross-checked WITHOUT an admin key (real use must never need one) --")
from spendguard import ledger_sync as _ls
from spendguard import workdone as _workdone
from spendguard.analyze.reconciliation import reconcile_openai as _reconcile_openai
from unittest.mock import patch
_prior_day = (datetime.date.fromisoformat(DAY) - datetime.timedelta(days=1)).isoformat()
pathlib.Path(config.RT_LOG).write_text(
    json.dumps({"day": _prior_day, "cost": 50.0}) + "\n"
    + json.dumps({"day": DAY, "cost": 100.0}) + "\n")
c = _ls.realtime_check(125.0, since=DAY)
check("the comparator is the gate's OWN log and needs no provider admin key",
      c["log"] == 100.0 and c["over"] == 25.0)
check("a ledger above its own log reports the overhang",
      c["over"] == 25.0 and c["under"] == 0.0)
c_under = _ls.realtime_check(75.0, since=DAY)
check("it measures BOTH directions", c_under["under"] == 25.0 and c_under["over"] == 0.0)
# NAMED-GAP DELETION (agentic_wiring_inventory.md): docstring text was redundant with this window check.
c2 = _ls.realtime_check(100.0, since=DAY)
check("windows must match — a month of ledger vs an all-time log is the wolf-crying bug",
      c2["log"] == 100.0 and c2["over"] == 0.0 and c2["under"] == 0.0
      and c2["excluded_log_rows"]["out_of_window"] == 1)

AUDIT_FIXTURE = {"providers_evaluated": {"openai": {"status": "evaluated"},
                                      "anthropic": {"status": "not evaluated",
                                                    "reason": "no Anthropic batch audit exists"}},
              "complete": True, "anthropic": {"batches": 0, "counted_usd": 0.0},
              "unaccounted_reasons": {}, "standing_gap": {"status": "evaluated", "count": 0}}

print("-- a day whose number is a spread ARTIFACT is not labelled as a finding --")
_orig_provider_days = _ls._provider_batch_by_day
_orig_by_day = budget.by_day
_orig_ledger_start = budget.ledger_start
_orig_rollup_workdone = _workdone.rollup_workdone
_workdone.rollup_workdone = lambda since=None, by=None: []
_ls._provider_batch_by_day = lambda since, *, batches: ({"2026-08-01": 100.0, "2026-08-02": 100.0,
                                              "2026-08-03": 100.0}, 0)
def _status_days(kind=None, since=None, exclude_reconciled=False):
    if kind != "batch":
        return {}
    if exclude_reconciled:
        return {"2026-08-01": 100.0, "2026-08-02": 50.0, "2026-08-03": 120.0}
    return {"2026-08-01": 120.0, "2026-08-02": 50.0, "2026-08-03": 120.0}
budget.by_day = _status_days
budget.ledger_start = lambda kind=None: "2026-08-01"
try:
    status_output = io.StringIO()
    with (patch.object(_reconcile_openai, "load_key", return_value=None),
          patch.object(_reconcile_openai, "fetch_batches", return_value=[]),
          patch.object(_ls, "audit_completeness", return_value=AUDIT_FIXTURE),
          contextlib.redirect_stdout(status_output)):
        _ls.sync("2026-08-01")
finally:
    _ls._provider_batch_by_day = _orig_provider_days
    budget.by_day = _orig_by_day
    budget.ledger_start = _orig_ledger_start
status_lines = status_output.getvalue().splitlines()
def _expected_day_status(day, provider, accounted, live, status):
    return (f"  {day:<12}{('$%.2f' % provider):>11}{('$%.2f' % accounted):>11}"
            f"{('$%.2f' % live):>11}{('$%+.2f' % (provider - accounted)):>11}  {status}")
check("days carrying backfill render the not-comparable status",
      _expected_day_status("2026-08-01", 100.0, 120.0, 100.0,
                           "— (backfill spread across days; compare the NET, not this row)") in status_lines)
check("…and only stand-alone days get an over/under verdict",
      _expected_day_status("2026-08-02", 100.0, 50.0, 50.0, "under-covered") in status_lines
      and _expected_day_status("2026-08-03", 100.0, 120.0, 120.0, "over-covered") in status_lines)

def _materiality_output(accounted):
    original_provider = _ls._provider_batch_by_day
    original_by_day = budget.by_day
    original_start = budget.ledger_start
    _ls._provider_batch_by_day = lambda since, *, batches: ({DAY: 100.0}, 0)
    budget.by_day = lambda kind=None, since=None, exclude_reconciled=False: (
        {DAY: accounted} if kind == "batch" else {})
    budget.ledger_start = lambda kind=None: DAY
    try:
        output = io.StringIO()
        with (patch.object(_reconcile_openai, "load_key", return_value=None),
              patch.object(_reconcile_openai, "fetch_batches", return_value=[]),
              patch.object(_ls, "audit_completeness", return_value=AUDIT_FIXTURE),
              contextlib.redirect_stdout(output)):
            _ls.sync(DAY)
        return output.getvalue()
    finally:
        _ls._provider_batch_by_day = original_provider
        budget.by_day = original_by_day
        budget.ledger_start = original_start

check("the same materiality applies both ways (no softer bar for over-counting)",
      "  ✓ no material over-count — $3.00 above provider truth (unreconciled ceiling estimates)."
      in _materiality_output(103.0).splitlines()
      and ("  ⚠ OVER-COVERED by $3.01 (103% of provider truth) — the ledger claims MORE than "
           "the provider billed. Batch estimates are max_tokens CEILINGS, so some overhang is expected "
           "until they are trued down: run `spendguard saas reconcile` (free), then re-check. Whatever "
           "survives that was never real spend — find it with `spendguard quarantine`.")
      in _materiality_output(103.01).splitlines())
_workdone.rollup_workdone = _orig_rollup_workdone
print("-- EMBEDDINGS: a batch bills the SUM but the window bounds each ITEM (the batched-embedding bug) --")
# WHAT WENT WRONG: client.embeddings.create(model=…, input=[…1000 strings…]) bills the SUM of the list, but
# every embeddings model's context window (8,191) applies PER ITEM. The rail computed per_req = sum/1_request,
# saw sum > 8,191, declared IMPOSSIBLE, and QUARANTINED a legitimate batch — so a bake-off that embedded 1000
# short strings recorded $0 and lost its vectors. The fix threads per_item_max (the largest single input) so
# the bound is checked against the ITEM, never the batch total. text-embedding-3-large is a REAL model already
# priced in pricing._FALLBACK — the price is read from there, never a literal; only its window is seeded here.
# (The ledger end-to-end — a real batch is recorded, not voided — lives in test_batched_embedding_not_quarantined.py,
#  which runs under the sqlite backend; the quarantine tag only persists there, not under this file's memory backend.)
EMB = "text-embedding-3-large"
EMB_WINDOW = 8_191            # OpenAI's published context window for the text-embedding-3 family (a named bound)
pricing.CONTEXT_LIMITS[EMB] = {"max_input_tokens": EMB_WINDOW}     # MODEL's 1M limit is left intact for earlier checks
check("the embeddings model's window resolves", pricing.max_input_tokens(EMB) == EMB_WINDOW)
check("…and it is priced from the built-in table, not invented", pricing.realtime_cost(EMB, 10_000, 0) > 0)

# Fixtures built from the REAL token counter, so no token count is ever hardcoded; the SUM must exceed the
# window while every item stays under it — that is the exact shape the old rail wrongly rejected.
SENTENCE = "The quick brown fox jumps over the lazy dog and then trots quietly back home. "
_unit_ct = gate._ct(SENTENCE)
N = (EMB_WINDOW // max(_unit_ct, 1) + 1) * 3          # enough items that the batch SUM comfortably clears the window
kw = {"model": EMB, "input": [SENTENCE] * N}
SUM = gate._est_oai_embeddings(kw)[1]                 # the billable total (what the provider actually charges)
MAXITEM = gate._embed_per_item_max(kw)               # the largest single input — the quantity the window bounds
BIG = "word " * (EMB_WINDOW + 500)                    # ONE string whose token count exceeds the window
big_ct = gate._embed_per_item_max({"model": EMB, "input": [BIG]})
check("precondition: the batch SUM exceeds the window (so the old sum-based check WOULD fire)", SUM > EMB_WINDOW, f"{SUM}")
check("precondition: every item fits the window (so the batch is legitimate)", MAXITEM <= EMB_WINDOW, f"{MAXITEM}")
check("precondition: the single big string exceeds the window", big_ct > EMB_WINDOW, f"{big_ct}")

print("-- _embed_per_item_max sizes the LARGEST single input, per input shape --")
check("a str is its own token count", gate._embed_per_item_max({"input": SENTENCE}) == gate._ct(SENTENCE))
check("a list[str] is the LARGEST item, never the sum",
      gate._embed_per_item_max({"input": ["a", SENTENCE, "bb"]}) == gate._ct(SENTENCE))
check("a bare list[int] is ONE pre-tokenized doc → len (NOT maxed to 1)",
      gate._embed_per_item_max({"input": [1, 2, 3, 4, 5]}) == 5)
check("a list[list[int]] is the largest doc's length",
      gate._embed_per_item_max({"input": [[1, 2], [1, 2, 3, 4], [9]]}) == 4)
check("no input → None (no opinion)", gate._embed_per_item_max({}) is None)
check("empty list → 0", gate._embed_per_item_max({"input": []}) == 0)

print("-- the rail, on the SAME batch, with and without the per-item bound (the fix is load-bearing) --")
check("WITHOUT per_item_max the sum-based rail wrongly quarantines the legit batch (this IS the bug)",
      gate._implausible_estimate(EMB, SUM, 1)[0] is True)
check("WITH per_item_max the same batch is judged plausible (the fix)",
      gate._implausible_estimate(EMB, SUM, 1, per_item_max=MAXITEM)[0] is False)
bad_e, facts_e = gate._implausible_estimate(EMB, SUM + big_ct, 1, per_item_max=big_ct)
check("a single item past the window is still impossible (rail intact)", bad_e is True)
check("…the reported bound applies to the largest item and retains the batch total",
      facts_e["per_req"] == big_ct and facts_e["in_tok"] == SUM + big_ct and facts_e["limit"] == EMB_WINDOW)
check("…the guidance explains exactly which embedding input to fix",
      facts_e["message"] ==
      (f"a single embeddings input is {big_ct:,.0f} tokens, but {EMB}'s context "
       f"window is {EMB_WINDOW:,} — the provider rejects that ITEM. The batch SUM "
       f"({SUM + big_ct:,.0f}) is fine; only this one item is too big."))
check("the per-item bound is inclusive (== window is fine)",
      gate._implausible_estimate(EMB, EMB_WINDOW * 5, 1, per_item_max=EMB_WINDOW)[0] is False)
check("one token past the per-item bound fires",
      gate._implausible_estimate(EMB, EMB_WINDOW * 5, 1, per_item_max=EMB_WINDOW + 1)[0] is True)

print("-- a wrongly-quarantined BILLED row can be RECOVERED (unquarantine_charge), and counts again --")
# The batched-embedding bug voided real, provider-BILLED embedding calls. Recovery reverses the void so the
# ledger stops under-counting real spend — the mirror of quarantine_charge, through the same audited update().
# a distinctive cost so the row is fetchable by id — recovery targets by row id (rows can share a second, which
# is exactly why unquarantine_charge/the recovery script key on the exact id, never a timestamp).
budget.record_charge("openai", EMB, "realtime", 0.0517, project="rec", basis=budget.BASIS_BILLED)
_recid = next(r["id"] for r in budget._ledger().query()
              if _L.to_dec(r.get("realtime_usd")) == _L.to_dec("0.0517"))
_before = budget.spent_since(DAY)
budget.quarantine_charge(row=_recid, reason="test: batched-embedding false positive")
check("the billed row, once quarantined, drops out of the total",
      abs(budget.spent_since(DAY) - (_before - 0.0517)) < 5e-3, f"{budget.spent_since(DAY)} vs {_before - 0.0517}")
_qn = len(budget.quarantined_since(DAY))
check("exactly one row is recovered", budget.unquarantine_charge(row=_recid, reason="test recover") == 1)
check("recovering re-adds it to the spend total", abs(budget.spent_since(DAY) - _before) < 5e-3,
      f"{budget.spent_since(DAY)} vs {_before}")
check("…and it drops OFF the quarantine list", len(budget.quarantined_since(DAY)) == _qn - 1)
_recrow = budget._ledger().get(_recid)
check("the recovered row is POSTED with the (impossible-estimate) label cleared",
      _recrow and _recrow["status"] == "posted" and _recrow["conv_id"] != budget.QUARANTINE_CONV)
check("re-running recover is a no-op (idempotent — nothing left to recover)",
      budget.unquarantine_charge(row=_recid) == 0)

print(f"\n{'[FAIL]' if failures else 'OK'} test_estimate_plausibility: {len(failures)} failure(s)")
sys.exit(1 if failures else 0)
