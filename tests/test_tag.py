"""tag.py — the project-attribution cascade (the FREE deterministic pass + move/estimate). Money-relevant: wrong
tags = wrong P&L. Pure, offline, isolated SPENDGUARD_HOME. Script-style (ck + sys.exit) like the rest of the suite."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-tag-")
import os, sys, tempfile, atexit, shutil

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-tag-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from spendguard import tag, budget, conv
conv._DEFAULT_TDIR = tempfile.mkdtemp(prefix="spendguard-tag-transcripts-")
atexit.register(shutil.rmtree, conv._DEFAULT_TDIR)
from spendguard import ledger as L
from functools import partial
from _script_checks import record_script_check, seed_test_spend_event

fails = []
_insert = partial(seed_test_spend_event, provider="openai", model="gpt-5.5",
                  timestamp_suffix="T00:00:00+00:00", source="test",
                  dedup_fields=("day", "kind", "cost", "project"))

# ── retag_deterministic: meta → 'llm-spendguard'; empty workload → the repo project; existing tags untouched ──
_insert(day="2026-06-01", kind="meta", cost=1.0, project="")          # → llm-spendguard
_insert(day="2026-06-01", kind="batch", cost=2.0, project="")         # → repo project (budget._project())
_insert(day="2026-06-02", kind="batch", cost=3.0, project="already")  # must NOT be overridden
proj = budget._project()
changed = tag.retag_deterministic()
record_script_check(fails, "retag_deterministic changed exactly the 2 empty rows", changed == 2)

def _proj_of(kind, cost):
    # costs are distinct in this fixture, so the amount identifies the row (in whichever money column it lands)
    want = L.to_dec(cost)
    for r in budget._ledger().query():
        if any(L.to_dec(r.get(c)) == want for c in L.USD_COLS):
            return r["project_primary"]
    return None
record_script_check(fails, "meta row → 'llm-spendguard'", _proj_of("meta", 1.0) == "llm-spendguard")
record_script_check(fails, "empty workload row → the repo project", _proj_of("batch", 2.0) == proj and proj not in ("", None))
record_script_check(fails, "already-tagged row is NOT overridden", _proj_of("batch", 3.0) == "already")
record_script_check(fails, "re-running is a no-op (nothing empty left)", tag.retag_deterministic() == 0)

# ── ambiguous_count: untagged rows remaining (0 after the free pass when everything had context) ──
record_script_check(fails, "ambiguous_count is 0 after the deterministic pass", tag.ambiguous_count() == 0)
_insert(day="2026-06-03", kind="batch", cost=4.0, project="")         # a fresh untagged row
record_script_check(fails, "ambiguous_count counts a fresh untagged row", tag.ambiguous_count() == 1)

# ── move_project: case-insensitive re-tag across the ledger ──
_insert(day="2026-06-04", kind="batch", cost=5.0, project="Documents")
_insert(day="2026-06-04", kind="batch", cost=6.0, project="documents")
moved = tag.move_project("DOCUMENTS", "vision-pipeline")   # case-insensitive match
record_script_check(fails, "move_project re-tags both case variants (case-insensitive)", moved == 2)
n_vp = budget._ledger().count_events(where={"project_primary": "vision-pipeline"})
n_doc = budget._ledger().count_events(filt="lower(COALESCE(project_primary,''))='documents'")
record_script_check(fails, "after move: both rows are 'vision-pipeline', none left as documents", n_vp == 2 and n_doc == 0)

# ── estimate_llm_retag: ZERO-SPEND estimate (per the API spend protocol), exact formula ──
# The estimate names the DECLARED recall model (advisor.recall_model), not a hardcoded id.
from spendguard.store.configuration import recall_model
est = tag.estimate_llm_retag()
exp = round(tag.ambiguous_count() / 25 * 0.0008, 6)   # 6dp: a small batch's estimate must not round to $0.00
record_script_check(fails, "estimate_llm_retag returns {rows, est_usd, model, note}, est = rows/25*0.0008 (6dp, honestly nonzero)",
   est["rows"] == tag.ambiguous_count() and est["est_usd"] == exp and est["model"] == recall_model() and "llm-spendguard" in est["note"])

# ── cmd: dispatch + return codes ──
record_script_check(fails, "cmd move → 0", tag.cmd(["move", "a", "b"]) == 0)
record_script_check(fails, "cmd estimate → 0", tag.cmd(["estimate"]) == 0)
record_script_check(fails, "cmd (no args) → usage, returns 1", tag.cmd([]) == 1)

print(("\n[FAIL] " if fails else "\n[OK] ") + f"tag: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
