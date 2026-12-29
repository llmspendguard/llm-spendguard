"""Offline test for ledger_sync — local gate ledger vs PROVIDER billing (leak detection).

Every provider/network entry point is stubbed (no network, no LLM, no Admin key). We seed local
batch rows via the budget ledger under an isolated SPENDGUARD_HOME, feed canned per-day provider
totals, and assert the diff / leak / coverage figures.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ledger-sync-")
from _script_checks import capture_fake_anthropic_cache
import os, sys, tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-ledger-sync-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

import json
from datetime import datetime, timezone
from spendguard import ledger_sync as LS, budget
from spendguard.store.reference_data import pricing as _ledger_sync_pricing

# Offline tests must never scan the operator's real conversation archive.
from spendguard import conv as _offline_conv
_offline_conv._DEFAULT_TDIR = tempfile.mkdtemp(prefix="sg-offline-transcripts-")

failures = 0


def check(label, cond):
    global failures
    ok = bool(cond)
    if not ok:
        failures += 1
        raise AssertionError(label)
    print(f"  [{'OK' if ok else 'FAIL'}] {label}")


# ── seed local gate-recorded batch spend over three days; provider stub will bill MORE on one day ──
DAYS = ["2026-06-01", "2026-06-02", "2026-06-03"]
EXPECTED_OWNED_RECONCILIATION_ROWS = 2
# gate saw $10 on d1, $20 on d2, $0 on d3 (the leak day)
def _seed(day, provider, model, kind, cost, project):
    """Seed the money-of-record (spend_events) on a chosen DAY through the production charge→event mapping, so
    markers/kinds/dates land exactly as a real charge would (the readers now read spend_events, not charges)."""
    ev = budget.charge_to_event(provider, model, kind, float(cost))
    ev["project_primary"] = project.lower(); ev["projects"] = [project.lower()] if project else []
    ev["occurred_at"] = ev["ts_utc"] = day + "T00:00:00+00:00"
    ev["source"] = ev["recorded_by"] = "test"
    ev["dedup_key"] = "test:%s:%s:%s:%s:%s" % (day, provider, model, kind, cost)
    budget._ledger().record_event(ev)


_seed(DAYS[0], "openai", "gpt-5.5", "batch", 10.0, "nlp-pipeline")
_seed(DAYS[1], "openai", "gpt-5.5", "batch", 20.0, "nlp-pipeline")
# a realtime + a meta row so the kind filters are exercised
_seed(DAYS[1], "openai", "gpt-5.5", "realtime", 4.0, "nlp-pipeline")
_seed(DAYS[1], "anthropic", "claude-opus-4-8", "meta", 1.5, "llm-spendguard")

SINCE = DAYS[0]
# provider billed: d1 $10 (matches), d2 $20 (matches), d3 $30 (gate saw $0 → LEAK $30)
PROV = {DAYS[0]: 10.0, DAYS[1]: 20.0, DAYS[2]: 30.0}
PENDING = 7


def stub_provider(since, batches=None):
    return dict(PROV), PENDING


print("-- _provider_batch_by_day: REAL fn, inner provider readers stubbed (no network) --")
from spendguard import report
from spendguard import reconcile_anthropic as _anth
report.openai_by_day = lambda since=None, batches=None: ({DAYS[0]: 10.0, "2026-05-01": 99.0}, 5)   # incl. a pre-`since` day
_anth.cost_by_day = lambda since=None, strict_fetch=False, until=None: capture_fake_anthropic_cache(({DAYS[1]: 20.0}, {}))
pb, pend = LS._provider_batch_by_day(SINCE)
check("merges openai+anthropic per day", abs(pb.get(DAYS[0], 0) - 10.0) < 1e-9 and abs(pb.get(DAYS[1], 0) - 20.0) < 1e-9)
check("drops days before `since`", "2026-05-01" not in pb)
check("pending passthrough from openai", pend == 5)

print("-- _provider_batch_by_day: provider errors leave totals unknown --")
def _oai_boom(since=None):
    raise RuntimeError("oai down")
def _anth_boom(since=None, strict_fetch=False, until=None):
    raise RuntimeError("anth down")
report.openai_by_day = _oai_boom
_anth.cost_by_day = _anth_boom
try:
    LS._provider_batch_by_day(SINCE)
except LS.LeakProviderFetchError as exc:
    check("failed source makes totals and pending unknown", "openai" in str(exc))
else:
    check("failed source makes totals and pending unknown", False)

LS._provider_batch_by_day = stub_provider   # NO network: canned per-day provider totals

print("-- _compute: diff / leak / coverage from canned provider + seeded local --")
c = LS._compute(since=SINCE)
check("since echoed", c["since"] == SINCE)
check("prov dict carried through", c["prov"] == PROV)
check("local_batch d1=10", abs(c["local_batch"].get(DAYS[0], 0) - 10.0) < 1e-9)
check("local_batch d2=20", abs(c["local_batch"].get(DAYS[1], 0) - 20.0) < 1e-9)
check("local_rt d2=4", abs(c["local_rt"].get(DAYS[1], 0) - 4.0) < 1e-9)
check("meta d2=1.5", abs(c["meta"].get(DAYS[1], 0) - 1.5) < 1e-9)
check("pending passthrough", c["pending"] == PENDING)
check("post_p = 60 (all >= cutoff)", abs(c["post_p"] - 60.0) < 1e-9)
check("post_l = 30 (accounted = gate here; no backfill rows seeded)", abs(c["post_l"] - 30.0) < 1e-9)
check("leak = 30 NET (provider 60 − accounted 30; d3 billed, in neither gate nor backfill)", abs(c["leak"] - 30.0) < 1e-9)
check("coverage = 50%", abs(c["coverage"] - 50.0) < 1e-9)

print("-- leak_line: flags the NET shortfall + points to reconcile (not 'install the gate') --")
line = LS.leak_line(since=SINCE)
check("leak_line returns a string", isinstance(line, str))
check("leak_line flags the shortfall (behind provider) + points to reconcile", "behind provider" in line and "reconcile" in line)
check("leak_line shows the ~$30 figure", "$30.00" in line)
check("leak_line does NOT misframe it as 'install the gate'", "install" not in line)

print("-- leak_line: clean case (provider == local everywhere) --")
LS._provider_batch_by_day = lambda since: ({DAYS[0]: 10.0, DAYS[1]: 20.0}, 0)
clean = LS.leak_line(since=SINCE)
check("no-leak line reports priced batch dollar coverage", clean is not None and "dollar coverage" in clean and "accounted" not in clean)
check("no-leak line is not a shortfall alert", "behind provider" not in clean)

print("-- leak_line: None when there is nothing to compare --")
LS._provider_batch_by_day = lambda since: ({}, 0)
check("empty provider → None", LS.leak_line(since=SINCE) is None)

print("-- leak_line: unknown when _compute raises --")
def boom(since):
    raise RuntimeError("provider down")
LS._provider_batch_by_day = boom
check("exception → could not determine", "could not determine" in LS.leak_line(since=SINCE))

print("-- sync: prints the table + returns totals; leak path --")
from spendguard.analyze.reconciliation import reconcile_openai as _sync_openai
_sync_openai.load_key = lambda: None
_sync_openai.fetch_batches = lambda key: []
LS._provider_batch_by_day = stub_provider
r = LS.sync(since=SINCE)
check("sync provider total = 60", abs(r["provider"] - 60.0) < 1e-9)
check("sync local total = 30", abs(r["local"] - 30.0) < 1e-9)
check("sync coverage = 50%", abs(r["coverage"] - 50.0) < 1e-9)
check("sync leak = 30", abs(r["leak"] - 30.0) < 1e-9)

print("-- sync: clean / over-recorded / no-leak branches --")
# local > provider on a day → over-recorded branch; provider==local elsewhere → ok / no material leak
LS._provider_batch_by_day = lambda since, batches=None: ({DAYS[0]: 5.0, DAYS[1]: 20.0}, 3)
r2 = LS.sync(since=SINCE)
check("sync clean leak ~0", r2["leak"] < 0.5)
check("sync clean coverage >= 100% (local>=provider)", r2["coverage"] >= 100.0 - 1e-9)

print("-- sync: pre-ledger gap branch (since before ledger_start) --")
EARLY = "2026-05-15"
LS._provider_batch_by_day = lambda since, batches=None: ({EARLY: 99.0, DAYS[0]: 10.0, DAYS[1]: 20.0}, 0)
r3 = LS.sync(since=EARLY)   # ledger_start (2026-06-01) > since → pre-ledger rows excluded from post_*
check("pre-ledger provider not counted post-cutoff", abs(r3["coverage"] - 100.0) < 1e-9)

print("-- sync: no provider billing at all branch --")
LS._provider_batch_by_day = lambda since, batches=None: ({}, 0)
r4 = LS.sync(since="2026-07-01")
check("empty provider → 100% coverage default", abs(r4["coverage"] - 100.0) < 1e-9)
check("empty provider → no leak", r4["leak"] == 0.0)

print("-- audit_completeness: stubbed OpenAI batch enumeration + Anthropic cache (no network) --")
from spendguard import reconcile_openai as ro, reconcile_anthropic as ra
ro.load_key = lambda: "sk-test"
ro.fetch_batches = lambda k: [
    {"id": "b-counted", "status": "completed", "model": "gpt-5.5",
     "created_at": datetime.fromisoformat(DAYS[1]).replace(tzinfo=timezone.utc).timestamp(),
     "usage": {"input_tokens": 1_000_000, "output_tokens": 0}, "request_counts": {"completed": 5}},
    {"id": "b-zero", "status": "cancelled", "model": "gpt-5.5",
     "created_at": datetime.fromisoformat(DAYS[1]).replace(tzinfo=timezone.utc).timestamp(),
     "usage": {}, "request_counts": {"completed": 0}},
    {"id": "b-unaccounted", "status": "completed", "model": "gpt-5.5",
     "created_at": datetime.fromisoformat(DAYS[1]).replace(tzinfo=timezone.utc).timestamp(),
     "usage": {}, "request_counts": {"completed": 3}},   # completed but no usage → REAL gap
]
# seed an anthropic usage cache the audit reads off disk
os.makedirs(os.path.dirname(ra.CACHE_PATH), exist_ok=True)
json.dump({"anth-1": {"cost": 2.5}, "anth-2": {"cost": 1.0}}, open(ra.CACHE_PATH, "w"))

audit = LS.audit_completeness()
check("openai total batches = 3", audit["openai"]["total"] == 3)
check("openai counted = 1", audit["openai"]["counted"] == 1)
check("openai zero_cost = 1", audit["openai"]["zero_cost"] == 1)
check("openai counted_usd uses the current long-prompt batch rate",
      abs(audit["openai"]["counted_usd"] - _ledger_sync_pricing.batch_cost("gpt-5.5", 1_000_000, 0)) < 1e-9)
check("openai unaccounted = [b-unaccounted]", audit["openai"]["unaccounted"] == ["b-unaccounted"])
check("anthropic batches = 2", audit["anthropic"]["batches"] == 2)
check("anthropic counted_usd = 3.5", abs(audit["anthropic"]["counted_usd"] - 3.5) < 1e-9)
check("complete = False (an unaccounted batch exists)", audit["complete"] is False)

print("-- audit_completeness: complete=True when no unaccounted --")
ro.fetch_batches = lambda k: [
    {"id": "b1", "status": "completed", "model": "gpt-5.5",
     "created_at": datetime.fromisoformat(DAYS[1]).replace(tzinfo=timezone.utc).timestamp(),
     "usage": {"input_tokens": 1_000_000, "output_tokens": 0}, "request_counts": {"completed": 1}},
]
audit2 = LS.audit_completeness()
check("complete = True", audit2["complete"] is True)
check("no unaccounted ids", audit2["openai"]["unaccounted"] == [])

print("-- audit_completeness: provider errors captured per-provider (never crashes) --")
def _key_boom():
    raise RuntimeError("no openai key")
ro.load_key = _key_boom
import spendguard.reconcile_anthropic as _ra2
_ra2_cache = _ra2.CACHE_PATH
_ra2.CACHE_PATH = None        # os.path.exists(None) raises inside → anthropic error branch
audit_err = LS.audit_completeness()
check("openai error surfaced", "error" in audit_err["openai"])
check("anthropic error surfaced", "error" in audit_err["anthropic"])
check("complete False when providers errored", audit_err["complete"] is False)
_ra2.CACHE_PATH = _ra2_cache
ro.load_key = lambda: "sk-test"

print("-- reconcile_into_ledger: fully stubbed providers → per-project gap rows, idempotent --")
# stub every provider/network source the function reaches into
from spendguard import report, backfill, conv, saas
report.openai_by_day = lambda since=None, batches=None: ({DAYS[1]: 40.0}, 0)
ra.cost_by_day = lambda since=None, strict_fetch=False, until=None: capture_fake_anthropic_cache(({DAYS[1]: 5.0}, {}))
# evidence rows (provider-billed) used for per-project attribution; no conversation links → fallback project
backfill._openai_rows = lambda batches=None: [("openai", "gpt-5.5", 40.0, 1_000_000, 0, DAYS[1], "bx-oai")]
backfill._anthropic_rows = lambda cache=None: [("anthropic", "claude-opus-4-8", 5.0, 100, 100, DAYS[1], "bx-anth")]
conv.batch_project_map = lambda tdir=None: {}           # no conversation evidence → batches hit the fallback
# owns_account is STATED. A connection that omits it is now refused rather than assumed to own the
# account (reconcile.owner_ok) — absence is not permission, and this stub used to rely on it.
saas.saas_connection = lambda: {"project": "nlp-pipeline", "projects": ["nlp-pipeline"],
                     "owns_account": True}   # single-project → fallback = 'nlp-pipeline'

summ = LS.reconcile_into_ledger(since=SINCE)
check("provider_total = 45 (40 + 5)", abs(summ["provider_total"] - 45.0) < 1e-9)
check("gate_attributed = 30 (nlp-pipeline batch the gate saw)", abs(summ["gate_attributed"] - 30.0) < 1e-9)
check("ungoverned gap = 15 (45 - 30)", abs(summ["ungoverned"] - 15.0) < 1e-9)
check("gap_rows = 1", summ["gap_rows"] == 1)
check("gap attributed to nlp-pipeline", abs(summ["gap_by_project"].get("nlp-pipeline", 0) - 15.0) < 1e-9)
check("no provider errors", summ["errors"] == {})
check("both providers ok", set(summ["providers_ok"]) == {"openai", "anthropic"})

# idempotent: a reconciled row was written to spend_events, and re-running rebuilds (not double-counts)
recon_rows = budget._ledger().count_events(where={"recon_marker": "(provider-batch)"})
check("separate provider-owned reconciled rows written", recon_rows == EXPECTED_OWNED_RECONCILIATION_ROWS)
summ2 = LS.reconcile_into_ledger(since=SINCE)
recon_rows2 = budget._ledger().count_events(where={"recon_marker": "(provider-batch)"})
check("same provider-owned rows after re-run (idempotent)", recon_rows2 == EXPECTED_OWNED_RECONCILIATION_ROWS)
check("same gap on re-run", abs(summ2["ungoverned"] - 15.0) < 1e-9)

print("-- reconcile_into_ledger: provider fetch errors are surfaced, not hidden --")
def oai_boom(since=None, batches=None):
    raise RuntimeError("openai 500")
def anth_boom(since=None, strict_fetch=False, until=None):
    raise RuntimeError("anthropic 500")
report.openai_by_day = oai_boom
ra.cost_by_day = anth_boom
summ3 = LS.reconcile_into_ledger(since=SINCE)
check("openai error recorded", "openai" in summ3["errors"])
check("anthropic error recorded", "anthropic" in summ3["errors"])
check("both dropped from providers_ok", summ3["providers_ok"] == [])
check("failed provider totals and leak are unknown", summ3["provider_total"] is None and summ3["ungoverned"] is None)
check("failed provider coverage is unknown", summ3["coverage"] is None and summ3["complete"] is False)

print("-- reconcile_into_ledger: AGENTIC per-subconversation attribution, day<since skipped --")
report.openai_by_day = lambda since=None, batches=None: ({DAYS[1]: 40.0}, 0)
ra.cost_by_day = lambda since=None, strict_fetch=False, until=None: capture_fake_anthropic_cache(({}, {}))
backfill._openai_rows = lambda batches=None: [
    ("openai", "gpt-5.5", 40.0, 1_000_000, 0, DAYS[1], "bx-linked"),   # agentic → vision-pipeline
    ("openai", "gpt-5.5", 5.0, 100, 100, "2026-05-01", "bx-old"),       # day < since → skipped
    ("openai", "gpt-5.5", 9.0, 100, 100, DAYS[1], "bx-intent"),         # agentic → vision-pipeline
    # the gate-recorded nlp batch IS also provider-billed (every gated batch is). Including it keeps the fixture
    # realistic (provider_total ≥ gate_total) so the double-count cap is a no-op here — gate $30 + vision $49 = $79.
    ("openai", "gpt-5.5", 30.0, 1_000_000, 0, DAYS[1], "bx-nlp"),       # no segment evidence → fallback nlp-pipeline
]
backfill._anthropic_rows = lambda cache=None: []
# the AGENTIC classifier (mocked) attributes bx-linked + bx-intent → vision-pipeline. Fixtures are NOT regex-shaped;
# the resolver is the (mocked) per-subconversation classification, exactly as in prod. bx-nlp has no segment → fallback.
conv.batch_project_map = lambda tdir=None: {
    "bx-linked": {"project": "vision-pipeline", "evidenced": True},
    "bx-intent": {"project": "vision-pipeline", "evidenced": True},
}
saas.saas_connection = lambda: {"project": "nlp-pipeline", "projects": ["nlp-pipeline"], "owns_account": True}
summ_attr = LS.reconcile_into_ledger(since=SINCE)
# bx-linked ($40) + bx-intent ($9) both → vision-pipeline (no gate spend there) → a real gap row
check("vision-pipeline gap from agentic attribution = $49", abs(summ_attr["gap_by_project"].get("vision-pipeline", 0) - 49.0) < 1e-9)
check("nlp-pipeline has gate spend = provider → its gap suppressed (not in bucket)", "nlp-pipeline" not in summ_attr["gap_by_project"])
check("provider_total = $79 (vision $49 + nlp $30; pre-since bx-old excluded)", abs(summ_attr["provider_total"] - 79.0) < 1e-9)
check("NO double-count: gate_attributed + ungoverned ≤ provider_total", summ_attr["gate_attributed"] + summ_attr["ungoverned"] <= summ_attr["provider_total"] + 0.01)
# THE REGRESSION GUARD: bx-linked/bx-intent are evidenced → they MUST NOT land in 'unattributed'
check("evidenced batches never fall to 'unattributed'", summ_attr["gap_by_project"].get("unattributed", 0) < 1e-9)

print("-- reconcile_into_ledger: cross-classifier mismatch is CAPPED at provider truth (no double-count) --")
# gate recorded $30 under nlp (the seed). Provider evidence attributes the SAME $30 to vision (different classifier).
# Without the account-net cap: ledger = gate $30 + reconciled $30 = $60 = 2× the real $30. The cap holds it to $30.
report.openai_by_day = lambda since=None, batches=None: ({DAYS[1]: 30.0}, 0)
backfill._openai_rows = lambda batches=None: [("openai", "gpt-5.5", 30.0, 100, 0, DAYS[1], "bx-vis")]
conv.batch_project_map = lambda tdir=None: {"bx-vis": {"project": "vision-pipeline", "evidenced": True}}
summ_cap = LS.reconcile_into_ledger(since=SINCE)
check("double-count capped: gate + reconciled ≤ provider ($30, not $60)",
      summ_cap["gate_attributed"] + summ_cap["ungoverned"] <= summ_cap["provider_total"] + 0.01)
check("vision gap scaled toward 0 (account net = provider − gate = 0)", summ_cap["gap_by_project"].get("vision-pipeline", 0) < 0.5)

print("-- reconcile_into_ledger: multi-project saas → 'unattributed' fallback bucket --")
report.openai_by_day = lambda since=None, batches=None: ({DAYS[1]: 40.0}, 0)
ra.cost_by_day = lambda since=None, strict_fetch=False, until=None: capture_fake_anthropic_cache(({}, {}))
backfill._openai_rows = lambda batches=None: [("openai", "gpt-5.5", 40.0, 1_000_000, 0, DAYS[1], "bx-multi")]
backfill._anthropic_rows = lambda cache=None: []
conv.batch_project_map = lambda tdir=None: {}                            # no conversation evidence at all
saas.saas_connection = lambda: {"projects": ["nlp-pipeline", "vision-pipeline"],
                     "owns_account": True}   # >1 project → fallback = 'unattributed'
summ4 = LS.reconcile_into_ledger(since=SINCE)
check("no-evidence (no segment) gap lands in 'unattributed'", "unattributed" in summ4["gap_by_project"])

print("-- reconcile_into_ledger: saas.saas_connection raising → tolerated (except path) --")
def conn_boom():
    raise RuntimeError("no saas")
saas.saas_connection = conn_boom
conv.batch_project_map = lambda tdir=None: {}
summ5 = LS.reconcile_into_ledger(since=SINCE)
check("saas error → still attributes a gap", summ5["ungoverned"] > 0)
check("gap_by_project is a dict", isinstance(summ5["gap_by_project"], dict))

print("-- reconcile_into_ledger: connected NON-owner (owns_account=false) skips the shared-account gap --")
report.openai_by_day = lambda since=None, batches=None: ({DAYS[1]: 40.0}, 0)
ra.cost_by_day = lambda since=None, strict_fetch=False, until=None: capture_fake_anthropic_cache(({}, {}))
backfill._openai_rows = lambda batches=None: [("openai", "gpt-5.5", 40.0, 1_000_000, 0, DAYS[1], "bx-shared")]
backfill._anthropic_rows = lambda cache=None: []
conv.batch_project_map = lambda tdir=None: {}
saas.saas_connection = lambda: {"enabled": True, "project": "vision-pipeline", "owns_account": False}
summ_no = LS.reconcile_into_ledger(since=SINCE)
check("non-owner reconcile is skipped", bool(summ_no.get("skipped")))
check("non-owner records NO gap rows", summ_no["gap_rows"] == 0 and summ_no["gap_by_project"] == {})
saas.saas_connection = lambda: {"enabled": True, "project": "vision-pipeline", "owns_account": True}
summ_own = LS.reconcile_into_ledger(since=SINCE)
check("owner DOES reconcile the shared gap (not skipped)", not summ_own.get("skipped"))

print("-- reconcile_realtime: backfill realtime_log → ledger gap (idempotent) --")
from spendguard import config as _cfg
import spendguard.saas as _saas_rt
_saas_rt.saas_connection = lambda: {"project": "vision-pipeline"}   # single-project → fallback = vision-pipeline
RT_D1, RT_D2 = "2026-06-05", "2026-06-06"
with open(_cfg.RT_LOG, "w") as _f:
    _f.write(json.dumps({"day": RT_D1, "provider": "anthropic", "model": "claude-opus-4-8", "calls": 2, "cost": 3.0}) + "\n")
    _f.write(json.dumps({"day": RT_D2, "provider": "anthropic", "model": "claude-opus-4-8", "calls": 1, "cost": 5.0}) + "\n")
# the ledger already has $5 gate realtime on RT_D2 (no gap); RT_D1 has none → full $3 stranded gap. This MUST
# seed spend_events (via _seed): reconcile_realtime finds existing gate spend through the repointed readers, so a
# charges-only insert would be invisible to it and it would wrongly import the full $8 instead of the $3 gap.
_seed(RT_D2, "anthropic", "claude-opus-4-8", "realtime", 5.0, "vision-pipeline")
r1 = LS.reconcile_realtime(since=RT_D1)
check("reconcile_realtime: imports only the RT_D1 stranded gap ($3, 1 row)", abs(r1["imported"] - 3.0) < 1e-6 and r1["rows"] == 1)
from spendguard import ledger as _L
def _rt_marker_rows():
    return budget._ledger().query(where={"recon_marker": LS._RT_MARKER})
_mkr = _rt_marker_rows()
_mk = (float(sum((_L.to_dec(r.get("realtime_usd")) for r in _mkr), _L.to_dec(0))),
       _mkr[0]["project_primary"] if _mkr else None)
check("reconcile_realtime: marker row carries $3", abs(_mk[0] - 3.0) < 1e-6)
check("reconcile_realtime: gap attributed to the connection's project", _mk[1] == "vision-pipeline")
r2 = LS.reconcile_realtime(since=RT_D1)   # rebuild → must not double-count
_mk2 = float(sum((_L.to_dec(r.get("realtime_usd")) for r in _rt_marker_rows()), _L.to_dec(0)))
check("reconcile_realtime: idempotent on re-run", abs(_mk2 - 3.0) < 1e-6 and abs(r2["imported"] - 3.0) < 1e-6)

print("-- HARD RULE: ADMIN KEYS ARE DEV-ONLY — reconcile_realtime must NEVER write the ledger from admin --")
import spendguard.realtime_oracle as RTO
# Even if an admin oracle is reachable AND the env flag is set, the MAIN reconcile path must NOT consult it or record
# its output. Admin keys only cross-check in a SEPARATE dev tool; they are never a production reconcile input. (The
# admin-oracle-into-ledger path was deleted from reconcile_realtime — realtime is reconstructed agentically from the
# conversations instead, exactly like batch + GPU.)
RTO.by_project_day = lambda since: (
    [{"project": "lmm", "provider": "openai", "day": "2026-06-05", "cost": 900.0}],
    {"ours_total": 1000.0, "other_org": 50.0, "by_org": {"Healiom": 900.0}})
os.environ["SPENDGUARD_ADMIN_ORACLE"] = "1"
ro_r = LS.reconcile_realtime(since="2026-06-01")
os.environ.pop("SPENDGUARD_ADMIN_ORACLE", None)
check("admin-oracle path REMOVED: reconcile_realtime never reports source=admin-oracle", ro_r.get("source") != "admin-oracle")
from _script_checks import complete_test_push_rollup
complete_test_push_rollup(budget._ledger())
_oracle_rows = [row for row in budget.by_dims() if row.get("model") == "(realtime-oracle)"]
check("admin NEVER writes the ledger: 0 (realtime-oracle) rows even with SPENDGUARD_ADMIN_ORACLE set", len(_oracle_rows) == 0)

print("-- main(argv): exercises the CLI dry path (sync) --")
LS._provider_batch_by_day = stub_provider
check("main returns 0", LS.main(["--since", SINCE]) == 0)

print(f"\n{'[FAIL]' if failures else 'OK'} ledger_sync: {failures} failure(s)")
sys.exit(1 if failures else 0)
