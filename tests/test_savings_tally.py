"""Savings tally — the running "$ spendguard saved" as an HONEST third axis. Script-style, offline (no LLM, no net).

Guards the five pieces wired 2026-09-03:
  1. advisor  — a metered substitution to a CHEAPER model is credited (requested = baseline); a $0 plan substitution
     is NOT (that avoided-API value is the est-value axis — booking it here would double-count);
  2. compaction — a compaction event credits the avoided context re-read $ (conservative one-turn floor);
  3. saved_since — the tally splits CERTAIN (measured) from COUNTERFACTUAL and never blurs them;
  4. double-count guard — record_saving REFUSES the reserved 'plan' source (that IS est-value);
  5. savings_sanity — a saving many times the baseline is FLAGGED, not hidden; baseline 0 = unjudgeable, not flagged.
Plus a wiring check: the credit helpers are actually CALLED from the public paths (adapters.call / record_sessionstart).
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-savings-tally-")
import os
import sys
import tempfile
import json

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-savings-")
    _self = os.path.realpath(__file__)                    # contain the spawn: re-exec THIS file, validated under tests/
    _root = os.path.realpath(os.path.dirname(__file__)) + os.sep
    if not _self.startswith(_root):
        raise SystemExit("refusing to re-exec a path outside the test directory: %s" % _self)
    os.execv(sys.executable, [sys.executable, _self])

from _script_checks import record_script_check
from spendguard import guard, compaction, adapters, advisor, calls, models, pricing

fails = []



def _saved(source):
    return round(sum(r["k1"] for r in guard.by_dims_guarded() if r["source"] == source), 6)


# ── item 4: record_saving REFUSES the reserved 'plan' source (double-counts the est-value axis) ──
guard.record_saving("plan", 5.0)
record_script_check(fails, "item4: record_saving('plan') refused — no plan row booked (est-value, not the savings ledger)", _saved("plan") == 0.0)
guard.record_saving("cache", 2.0)                        # a normal (measured) source still records
record_script_check(fails, "a normal source still records", _saved("cache") == 2.0)

# ── item 2: a compaction event credits the avoided re-read $ (dropped tokens × cached-in rate) ──
_orig_price = pricing.price
pricing.price = lambda m: {"cached_in": 1.0}             # $1.00 / 1M cached-input tokens
compaction._credit_compaction_saving({"model": "m", "pre_context": 1_000_000}, 200_000)   # 800k dropped × $1/1M = $0.80
record_script_check(fails, "item2: compaction credited the avoided re-read $ (0.80)", _saved("compaction") == 0.80)
pricing.price = _orig_price
_pre = os.path.join(os.environ["SPENDGUARD_HOME"], "savings-pre.jsonl")
_post = os.path.join(os.environ["SPENDGUARD_HOME"], "savings-post.jsonl")
for _path, _tokens in ((_pre, 490_000), (_post, 40_000)):
    with open(_path, "w") as _fh:
        _fh.write(json.dumps({"message": {"usage": {"input_tokens": 10_000,
            "cache_read_input_tokens": _tokens, "cache_creation_input_tokens": 0, "output_tokens": 100},
            "model": "claude-opus-4-8"}}) + "\n")
_before_compaction = _saved("compaction")
compaction.record_precompact({"session_id": "savings-wiring", "transcript_path": _pre, "trigger": "auto"})
compaction.record_sessionstart({"session_id": "savings-wiring", "source": "compact", "transcript_path": _post})
record_script_check(fails, "item2 wiring: session start books a compaction-saving row",
                    _saved("compaction") > _before_compaction)

# ── item 1: a metered substitution to a CHEAPER model is credited 'advisor'; a $0 plan substitution is NOT ──
_orig_rt = pricing.realtime_cost
pricing.realtime_cost = lambda model, i, o: 0.10 if model == "expensive:m" else 0.02   # baseline (requested) = $0.10
# _book_substitution reads the baseline off r['substituted_from'] and books a saving only for a metered→cheaper swap.
adapters._book_substitution({"substituted_from": "expensive:m", "cost": 0.02, "in_tok": 100, "out_tok": 50})
record_script_check(fails, "item1: metered cheaper substitution credited 'advisor' (0.10 baseline − 0.02 actual = 0.08)", _saved("advisor") == 0.08)
_before = _saved("advisor")
adapters._book_substitution({"substituted_from": "expensive:m", "cost": 0.0, "in_tok": 100, "out_tok": 50})
record_script_check(fails, "item1: a $0 plan substitution is NOT booked as advisor (that is the est-value axis)", _saved("advisor") == _before)
pricing.realtime_cost = _orig_rt
WIRE_INTENT = "savings-tally-wiring"
models.record_effort("openai:gpt-5-mini", WIRE_INTENT, "low")
_orig_recommend, _orig_guarded, _orig_wiring_cost = advisor.recommend_models, adapters._call_guarded, pricing.realtime_cost
advisor.recommend_models = lambda *args, **kwargs: {
    "top": [{"id": "openai:gpt-5-mini", "why": "cheapest that holds"}], "ranked_from": 2, "note": None}
adapters._call_guarded = lambda model, prompt, **kwargs: {
    "text": "ok", "cost": 0.009, "in_tok": 50, "out_tok": 20, "provider": "openai",
    "model": "gpt-5-mini", "error": None, "executor": "api"}
pricing.realtime_cost = lambda model, in_tok, out_tok: 0.10
_before_decisions, _before_best_value = len(guard.decisions_since()), _saved("best-value")
try:
    with calls.context(intent=WIRE_INTENT):
        adapters.call("openai:gpt-5.5", "go", sig=WIRE_INTENT, reasoning="best-value", max_tokens=100)
finally:
    advisor.recommend_models, adapters._call_guarded, pricing.realtime_cost = _orig_recommend, _orig_guarded, _orig_wiring_cost
record_script_check(fails, "item1 wiring: adapters.call books the substitution decision + saving",
                    len(guard.decisions_since()) == _before_decisions + 1 and _saved("best-value") > _before_best_value)

# ── item 3: saved_since splits CERTAIN (measured) from COUNTERFACTUAL, total = sum, never blurred ──
s = guard.saved_since()
record_script_check(fails, "item3: cache counts as CERTAIN; advisor+compaction as COUNTERFACTUAL",
   s["by_source"].get("cache") == 2.0 and s["certain"] == 2.0 and round(s["counterfactual"], 6) == round(_saved("advisor") + _saved("best-value") + _saved("compaction"), 6))
record_script_check(fails, "item3: total = certain + counterfactual (a 3rd axis, not summed into real-$/est-value)",
   round(s["total"], 6) == round(s["certain"] + s["counterfactual"], 6))

# ── item 5: cross-check is TRANSPARENT — facts + decomposition, NO hand-picked plausibility verdict ──
cx = guard.savings_crosscheck(1000.0)
record_script_check(fails, "item5: cross-check returns the ratio as a FACT (saved/baseline), and NO threshold verdict",
   cx["ratio"] == round(cx["saved"] / 1000.0, 2) and "plausible" not in cx)
record_script_check(fails, "item5: the total is AUDITABLE — Σ(by_source) == saved (a bogus source is visible, not hidden in a total)",
   round(sum(cx["by_source"].values()), 6) == round(cx["saved"], 6) == round(s["total"], 6))
record_script_check(fails, "item5: baseline 0 → ratio None (unjudgeable), still no verdict", guard.savings_crosscheck(0.0)["ratio"] is None)

print(("[OK]" if not fails else "[FAIL]") + " savings tally: %d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
