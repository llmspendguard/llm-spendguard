"""Prompt-efficiency lint (prompts.py) + the pluggable judge seam (equivalence mode='custom:…').
Seeds a real calls table in the isolated HOME and checks each finding class fires on the shape it
hunts — and stays silent below thresholds. Offline, zero spend."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-prompt-lint-")
import os, sys, tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-prompts-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

import sqlite3
from _script_checks import record_script_check
from spendguard import prompts, config

fails = []
con = sqlite3.connect(config.db_path())
con.execute("""CREATE TABLE IF NOT EXISTS calls(
    id TEXT PRIMARY KEY, ts TEXT, chain TEXT, intent TEXT, caller TEXT, provider TEXT, model TEXT, kind TEXT,
    in_tok INTEGER, out_tok INTEGER, cost REAL, latency REAL,
    prompt_hash TEXT, prompt_snip TEXT, output_snip TEXT, finish TEXT,
    quality TEXT, quality_src TEXT, quality_conf REAL)""")
def row(i, intent, model="gpt-5.5", in_tok=100, out_tok=50, cost=0.01, finish="stop", snip="", kind=""):
    con.execute("INSERT INTO calls (id, ts, intent, model, in_tok, out_tok, cost, finish, prompt_snip, kind) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"{intent}-{i}", "2026-07-01T00:00:00", intent, model, in_tok, out_tok, cost, finish, snip, kind))

BOILER = "You are an expert clinical coder. Follow the 12 rules below exactly. Rules: " + "R" * 40
for i in range(8):
    row(i, "typing", snip=BOILER + f" item {i}")                      # long shared prefix ≥50% of prompt
for i in range(10):
    row(i, "rag-answer", in_tok=(400 if i < 8 else 4000))             # p95 ≫ 3× p50, spread > 500 tok
for i in range(6):
    row(i, "extract", out_tok=200, finish=("length" if i < 2 else "stop"))   # 2 truncations
for i in range(12):
    row(i, "classify", model=("gpt-5-nano" if i < 6 else "claude-opus-4-8"),
        cost=(0.001 if i < 6 else 0.05))                              # 50x cheaper alternative in the mix
for i in range(3):
    row(i, "tiny", snip=BOILER)                                       # below min_calls → silent
for i in range(25):
    row(i, "underbatched", in_tok=40, out_tok=15, cost=0.02, kind="realtime")   # many tiny REALTIME metered calls → pack/batch
for i in range(25):
    row(i, "alreadybatch", in_tok=40, out_tok=15, cost=0.02, kind="batch")      # already batched → NOT flagged
for i in range(25):
    row(i, "laneserved", in_tok=40, out_tok=15, cost=0.0, kind="realtime")      # $0 lane-served → nothing to save
for i in range(25):
    row(i, "interactive", in_tok=40, out_tok=15, cost=0.02, kind="realtime")    # tiny realtime, but the LLM rules NOT packable
con.commit(); con.close()

fs = prompts.lint()
kinds = {(f["intent"], f["kind"]) for f in fs}
record_script_check(fails, "boilerplate prefix flagged", ("typing", "boilerplate") in kinds)
record_script_check(fails, "context spread flagged", ("rag-answer", "context_spread") in kinds)
record_script_check(fails, "truncation flagged with a p99-based recommendation",
   any(f["kind"] == "truncation" and "max_tokens ≈" in f["next"] for f in fs))
record_script_check(fails, "model mix flagged as a measured cascade candidate",
   any(f["kind"] == "model_mix" and "experiment" in f["next"] for f in fs))
record_script_check(fails, "below min_calls stays silent", not any(f["intent"] == "tiny" for f in fs))
# ── batch_savings is OPT-IN + AGENTIC: absent from the $0 default lint; emitted only under judge_batchable, and only
#    for candidates an LLM rules PACKABLE (interactive workloads are skipped). Stub the verdict to stay offline. ──
record_script_check(fails, "batch_savings ABSENT from the $0 default lint (opt-in; never a free threshold-verdict)",
   not any(f["kind"] == "batch_savings" for f in fs))
prompts._batchable_verdict = lambda intent, model, n, med_in: {"batchable": intent == "underbatched", "why": "stub"}
fj = prompts.lint(judge_batchable=True)
jk = {(f["intent"], f["kind"]) for f in fj}
record_script_check(fails, "judge_batchable emits batch_savings for the PACKABLE candidate (priced saving > 0)",
   any(f["kind"] == "batch_savings" and f["intent"] == "underbatched" and (f["est_usd"] or 0) > 0 for f in fj))
record_script_check(fails, "an LLM-ruled-NOT-packable (interactive) candidate is NOT emitted", ("interactive", "batch_savings") not in jk)
record_script_check(fails, "already-batched calls are never candidates", ("alreadybatch", "batch_savings") not in jk)
record_script_check(fails, "$0 lane-served calls are never candidates (nothing to save)", ("laneserved", "batch_savings") not in jk)
record_script_check(fails, "batch_savings next step points at packing + the Batch API",
   all("Batch API" in f["next"] for f in fj if f["kind"] == "batch_savings"))
record_script_check(fails, "every finding carries a next step", all(f.get("next") for f in fs))
record_script_check(fails, "ranked by $ at stake", [f.get("est_usd") or 0 for f in fs] == sorted((f.get("est_usd") or 0 for f in fs), reverse=True))
record_script_check(fails, "intent filter narrows", {f["intent"] for f in prompts.lint(intent="typing")} == {"typing"})
record_script_check(fails, "boilerplate savings priced via pricing.py (not None for a priced model)",
   any(f["kind"] == "boilerplate" and f["est_usd"] for f in fs))

# ── the pluggable judge seam: mode='custom:<module.fn>' drives grade() ──
modtmp = tempfile.mkdtemp()
with open(os.path.join(modtmp, "myjudge.py"), "w") as f:
    f.write("def score(ref, out):\n    return 0.75 if ref != out else 1.0\n")
sys.path.insert(0, modtmp)
from spendguard import equivalence
record_script_check(fails, "custom judge called via mode=custom:", equivalence.grade("a", "b", mode="custom:myjudge.score") == (0.75, "custom"))
record_script_check(fails, "custom judge score clamped to 0..1",
   equivalence.grade("a", "a", mode="custom:myjudge.score") == (1.0, "custom"))

from _script_checks import cli_dispatch_preserves_owner_call
record_script_check(fails, "CLI wired: `spendguard prompts`",
                    cli_dispatch_preserves_owner_call("prompts", "spendguard.prompts:main", "none"))

print(("[OK]" if not fails else "[FAIL]") + " prompt-lint: %d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
