"""bulk_delegate — fan a batch of similar tasks across ALL good lanes concurrently, governed by dispatch, CHUNKED +
CHECKPOINTED so a crash resumes. Guards: _bulk_arms keeps each lane's BEST use-name and drops a proven-loser lane
(tried, won nothing) while keeping an untried one; the run spreads across the good lanes (round-robin); one erroring
task never wedges the batch; and a checkpoint makes a re-run SKIP finished tasks (resume, no re-pay). Offline:
adapters.call + dispatch stubbed, no LLM, no subprocess.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-bulk-delegate-")
import os
import sys
import tempfile

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-bulk-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard import lane_balance, lane_catalog, lane_bandit, adapters, dispatch, lane_economics      # noqa: E402


def ck(name, cond):
    ok = bool(cond)
    print(("  [OK] " if ok else "  [FAIL] ") + name)
    return [] if ok else [name]


fails = []
lane_catalog.arms = lambda flt=None: [("gemini", "g-low"), ("gemini", "g-high"), ("codex", "gpt-5.5"), ("zai-coding", "glm")]
lane_catalog.lane_provider = lambda l: {"gemini": "gemini", "codex": "openai", "zai-coding": "zai"}.get(l)
lane_bandit._arm_cooling = lambda l, u: False
lane_economics.prompt_lane_reserved = lambda lane: False        # default: nothing reserved (the reserved-guard is tested below)
lane_bandit.arm_stats = lambda intent: {
    ("gemini", "g-low"): {"winrate": 0.0, "trials": 2},     # gemini's WEAK variant (won nothing) — not the lane's best
    ("gemini", "g-high"): {"winrate": 1.0, "trials": 2},    # gemini's best variant
    ("codex", "gpt-5.5"): {"winrate": 1.0, "trials": 2},    # codex good
    ("zai-coding", "glm"): {"winrate": 0.0, "trials": 3},   # zai PROVEN loser for this intent → whole lane dropped
}

print("-- _bulk_arms: one BEST use-name per lane; a proven-loser lane dropped; untried kept --")
arms = lane_balance._bulk_arms("myintent")
fails += ck("gemini→g-high (its best) + codex; zai dropped (won nothing); gemini-low not chosen",
            set(arms) == {("gemini", "g-high"), ("codex", "gpt-5.5")})
lane_bandit.arm_stats = lambda intent: {}     # a cold intent (no trials) → every lane kept (explore)
fails += ck("a COLD intent keeps every lane (untried = optimistic explore)",
            {a[0] for a in lane_balance._bulk_arms("cold")} == {"gemini", "codex", "zai-coding"})
# the rest of the run uses a clean TWO-good-lane world so the round-robin spread is unambiguous
lane_catalog.arms = lambda flt=None: [("gemini", "g-high"), ("codex", "gpt-5.5")]
lane_bandit.arm_stats = lambda intent: {("gemini", "g-high"): {"winrate": 1.0, "trials": 2},
                                        ("codex", "gpt-5.5"): {"winrate": 1.0, "trials": 2}}

class _CallRecorder:
    """A stand-in for adapters.call that records calls in INSTANCE state (self.calls, mutated via the self param —
    no free module list to orphan). It mirrors adapters.call's REAL signature and CONTRACT so bugs the earlier **kw
    stub hid — an unknown kwarg (`_no_sub`), no output budget — fail this test offline. It also HONORS
    no_metered_fallback: for the 'WOULDBILL' sentinel it returns a $cost answer normally, or a refusal error row when
    no_metered_fallback is set — so --refuse-billed is provable without a real lane."""

    def __init__(self):
        self.calls = []

    def __call__(self, model, prompt, max_tokens=None, system=None, reasoning=None, schema=None,
                 timeout_s=None, sig=None, retries=2, files=None, _no_guard=False, no_metered_fallback=False,
                 images=None, no_substitution=False, **kw):   # **kw mirrors real adapters.call's **aliases (absorbs _route etc.)
        assert max_tokens is not None or sig, "adapters.call needs max_tokens or sig (an output budget)"
        self.calls.append({"model": model, "prompt": prompt, "system": system,
                           "no_metered_fallback": no_metered_fallback, "schema": schema})
        if prompt == "BOOM":
            raise RuntimeError("boom")
        if prompt == "WOULDBILL":                        # a task the lane misses → would fall back to metered
            if no_metered_fallback:
                return {"text": None, "error": "refused: would bill metered API", "cost": None}
            return {"text": "billed-answer", "cost": 0.01}   # fallback allowed → a metered ($cost) answer
        if prompt == "SUBST":                            # the intended lane MISSED and a DIFFERENT lane's plan served it:
            return {"text": "sub-answer", "cost": 0, "executor": "codex",   # result carries the SUBSTITUTE's provider/
                    "provider": "openai", "model": "gpt-5.5",               # model/executor (call() routes through it),
                    "substituted_from": model}                             # + provenance of the arm originally picked
        if prompt == "FLAKY":                            # errors on its FIRST attempt, succeeds when RETRIED on resume
            seen = sum(1 for c in self.calls if c["prompt"] == "FLAKY")     # includes THIS call (appended above)
            return {"text": None, "error": "flaky first fail", "cost": None} if seen == 1 else {"text": "flaky-ok", "cost": 0}
        return {"text": f"ans::{model}::{prompt}", "cost": 0}


_rec = _CallRecorder()
adapters.call = _rec
dispatch.acquire = lambda *a, **k: 0.0
dispatch.release = lambda *a, **k: None

print("\n-- fans across the good lanes (round-robin), results in task order --")
res = lane_balance.bulk_delegate(["t0", "t1", "t2", "t3"], "myintent")
fails += ck("all 4 tasks answered, in order", len(res) == 4 and all(res[i]["text"] and f"t{i}" in res[i]["text"] for i in range(4)))
fails += ck("spread across BOTH good lanes (both use-names appear)",
            {res[i]["use_name"] for i in range(4)} == {"g-high", "gpt-5.5"})

print("\n-- one erroring task does NOT wedge the batch --")
res2 = lane_balance.bulk_delegate(["a", "BOOM", "c"], "myintent")
fails += ck("the bad task carries an error; the others still succeed",
            res2[0]["text"] and res2[1].get("error") and res2[2]["text"])

print("\n-- checkpoint: a re-run RESUMES (skips finished tasks, no re-pay) --")
ckpath = os.path.join(os.environ["SPENDGUARD_HOME"], "ck.jsonl")
lane_balance.bulk_delegate(["x", "y", "z"], "myintent", checkpoint=ckpath)
n_before = len(_rec.calls)
res3 = lane_balance.bulk_delegate(["x", "y", "z"], "myintent", checkpoint=ckpath)   # same tasks + checkpoint → resume
fails += ck("re-run made ZERO new calls (fully resumed from checkpoint)", len(_rec.calls) == n_before)
fails += ck("resumed results are intact", all(r.get("text") for r in res3))

print("\n-- expired checkpoint remains terminal on resume --")
import json as _checkpoint_json
with open(ckpath) as checkpoint_file:
    checkpoint_rows = [_checkpoint_json.loads(line) for line in checkpoint_file]
checkpoint_rows[0]["r"].update(text=None, outcome="deadline_exceeded", reason="past_grace")
with open(ckpath, "w") as checkpoint_file:
    for checkpoint_row in checkpoint_rows:
        checkpoint_file.write(_checkpoint_json.dumps(checkpoint_row) + "\n")
n_before = len(_rec.calls)
res_expired = lane_balance.bulk_delegate(["x", "y", "z"], "myintent", checkpoint=ckpath)
fails += ck("expired task remains failed without redispatch", len(_rec.calls) == n_before
            and sum(row.get("outcome") == "deadline_exceeded" for row in res_expired) == 1)

print("\n-- rows carry the MODEL that answered (provenance for trust-labeled artifacts) --")
resm = lane_balance.bulk_delegate(["m0", "m1"], "myintent")
fails += ck("every row has a 'model' field", all(r.get("model") for r in resm))

print("\n-- --system reaches adapters.call on every task (sent once, not duplicated into each) --")
_rec.calls.clear()
lane_balance.bulk_delegate(["s0", "s1"], "myintent", system="SHARED-INSTRUCTION")
fails += ck("system passed through to every underlying call", _rec.calls and all(c["system"] == "SHARED-INSTRUCTION" for c in _rec.calls))

print("\n-- refuse_billed: no_metered_fallback reaches the call; a would-bill task ERRORS, never bills --")
_rec.calls.clear()
resr = lane_balance.bulk_delegate(["WOULDBILL"], "myintent", refuse_billed=True)
fails += ck("refuse_billed → no_metered_fallback=True on the call", all(c["no_metered_fallback"] for c in _rec.calls))
fails += ck("would-bill task returns an error row, billed=False (no spend)", resr[0].get("error") and not resr[0].get("billed"))
resb = lane_balance.bulk_delegate(["WOULDBILL"], "myintent")     # default: fallback allowed
fails += ck("default (no refuse) lets it fall back to metered (billed=True)", resb[0].get("billed") is True)

print("\n-- checkpoint keyed by CONTENT: a REORDERED list maps by meaning; a stale POSITIONAL checkpoint is ignored --")
ckc = os.path.join(os.environ["SPENDGUARD_HOME"], "ck_content.jsonl")
lane_balance.bulk_delegate(["A", "B", "C"], "myintent", checkpoint=ckc)
_rec.calls.clear()
res_re = lane_balance.bulk_delegate(["C", "A", "B"], "myintent", checkpoint=ckc)   # SAME tasks, DIFFERENT order
fails += ck("reordered re-run made ZERO new calls (content-keyed, not positional)", len(_rec.calls) == 0)
fails += ck("each reordered task got ITS OWN content's result (C→C, A→A, B→B)",
            "::C" in (res_re[0].get("text") or "") and "::A" in (res_re[1].get("text") or "")
            and "::B" in (res_re[2].get("text") or ""))
import json as _json                                                              # noqa: E402
stale = os.path.join(os.environ["SPENDGUARD_HOME"], "ck_positional.jsonl")
with open(stale, "w") as f:                                                       # an OLD positional-format checkpoint
    f.write(_json.dumps({"i": 0, "r": {"text": "WRONG-STALE", "lane": "x"}}) + "\n")
_rec.calls.clear()
res_st = lane_balance.bulk_delegate(["fresh0", "fresh1"], "myintent", checkpoint=stale)
fails += ck("stale POSITIONAL checkpoint IGNORED — task 0 re-run, never given WRONG-STALE",
            "WRONG-STALE" not in (res_st[0].get("text") or "") and len(_rec.calls) >= 2)

print("\n-- (A) a row's lane / use_name / model NEVER cross — all describe the SAME (actual) dispatch record --")
def _consistent(r):
    lp = lane_catalog.lane_provider(r.get("lane"))          # api-fallback lanes aren't a subscription lane → no provider
    return lp is None or (r.get("model") or "").split(":", 1)[0] == lp
resA = lane_balance.bulk_delegate(["t0", "t1", "t2", "t3"], "myintent")
fails += ck("(A) every lane-served row: model's provider == the lane's provider (no gemini↔openai cross)",
            all(_consistent(r) for r in resA))
fails += ck("(A) use_name is the model in the row (same record, not the intended arm)",
            all((r.get("model") or "").split(":", 1)[-1] == r.get("use_name") for r in resA))
resS = lane_balance.bulk_delegate(["SUBST"], "myintent")    # the reported bug: substitution kept the INTENDED model
rS = resS[0]                                                # against the ACTUAL lane → lane:"gemini" model:"openai:…"
fails += ck("(A) a SUBSTITUTED row is the substitute's lane AND model, consistent (codex / openai:gpt-5.5)",
            rS.get("lane") == "codex" and rS.get("model") == "openai:gpt-5.5" and _consistent(rS))
fails += ck("(A) substitution provenance kept (substituted_from + the intended arm)",
            rS.get("substituted_from") and rS.get("intended"))

print("\n-- (B) resume RETRIES an errored checkpoint row (never counts it done) + reports resumed/dispatched --")
_rec.calls.clear()
ckf = os.path.join(os.environ["SPENDGUARD_HOME"], "ck_flaky.jsonl")
rF1 = lane_balance.bulk_delegate(["FLAKY"], "myintent", checkpoint=ckf)               # errors → an ERROR checkpoint line
fails += ck("first run: the flaky task errored (error row written to the checkpoint)",
            rF1[0].get("error") and not rF1[0].get("text"))
stF = {}
rF2 = lane_balance.bulk_delegate(["FLAKY"], "myintent", checkpoint=ckf, stats=stF)    # resume MUST retry the error row
fails += ck("(B) the errored task is RETRIED on resume and now succeeds (not silently 'done')",
            rF2[0].get("text") == "flaky-ok" and not rF2[0].get("error"))
fails += ck("(B) stats: the error row was re-dispatched, not resumed (resumed 0 · dispatched 1)",
            stF.get("resumed") == 0 and stF.get("dispatched") == 1)
cks = os.path.join(os.environ["SPENDGUARD_HOME"], "ck_succ.jsonl")
lane_balance.bulk_delegate(["p", "q"], "myintent", checkpoint=cks)                    # both succeed
stS = {}
lane_balance.bulk_delegate(["p", "q"], "myintent", checkpoint=cks, stats=stS)         # fully resumed
fails += ck("(B) a fully-successful resume: resumed 2 · dispatched 0", stS.get("resumed") == 2 and stS.get("dispatched") == 0)

print("\n-- Part 2: schema= is forwarded to adapters.call on every task (warden's JSON envelope rides the fan) --")
SCHEMA = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
_rec.calls.clear()
lane_balance.bulk_delegate(["e0", "e1"], "myintent", schema=SCHEMA)
fails += ck("Part2: bulk_delegate forwards schema= to adapters.call on every task",
            bool(_rec.calls) and all(c["schema"] is SCHEMA for c in _rec.calls))
_rec.calls.clear()
lane_balance.bulk_delegate(["e2"], "myintent")                 # no schema → schema=None reaches the call (default)
fails += ck("Part2: default (no schema) forwards schema=None", all(c["schema"] is None for c in _rec.calls))

print("\n-- Part 1: a RESERVED lane (self-use cap reached) gets NO discretionary bulk work (_bulk_arms path) --")
lane_economics.prompt_lane_reserved = lambda lane: lane == "codex"    # codex's prompt budget is held for real coding
_rec.calls.clear()
resR = lane_balance.bulk_delegate(["r0", "r1", "r2", "r3"], "myintent")
fails += ck("Part1: no task ran on the reserved lane (codex)",
            all(r.get("lane") != "codex" for r in resR) and all("codex" not in (c["model"] or "") for c in _rec.calls))
fails += ck("Part1: work still runs on the un-reserved lane (gemini)", all(r.get("text") for r in resR))
lane_economics.prompt_lane_reserved = lambda lane: True               # EVERY lane reserved → fail closed, never ride one
resAll = lane_balance.bulk_delegate(["z0", "z1"], "myintent")
fails += ck("Part1: all lanes reserved → error rows (never rides a reserved lane, never widens)",
            all(r.get("error") and "reserved" in r["error"] and not r.get("text") for r in resAll))
lane_economics.prompt_lane_reserved = lambda lane: False

print("\n-- Part 1 (the reported case): tier='cheap' fan must NOT ride a reserved protected lane --")
lane_catalog.lanes = lambda: ["gemini", "codex", "claude-code"]
lane_catalog.lane_model_for_tier = lambda ln, tier: {"gemini": "g-cheap", "codex": "gpt-cheap", "claude-code": "haiku"}.get(ln)
lane_catalog.lane_provider = lambda l: {"gemini": "gemini", "codex": "openai", "claude-code": "anthropic"}.get(l)
adapters._lane_cooling = lambda ln: False
lane_economics.prompt_lane_reserved = lambda ln: ln == "claude-code"   # policy:protect, ahead of pace, fee at risk
_rec.calls.clear()
resT = lane_balance.bulk_delegate(["c0", "c1", "c2", "c3"], "myintent", tier="cheap")
fails += ck("Part1: tier='cheap' fan does NOT ride the reserved claude-code lane (nor its haiku model)",
            all(r.get("lane") != "claude-code" for r in resT) and all("haiku" not in (c["model"] or "") for c in _rec.calls))
fails += ck("Part1: tier fan still runs on the un-reserved cheap lanes", all(r.get("text") for r in resT))
lane_economics.prompt_lane_reserved = lambda ln: False

print("\n-- Part 2: delegate with a schema SKIPS the text-only lane bandit (adapters.call handles the shape) --")
_bandit_hits = []
_orig_bandit, _orig_util, _orig_cfg = lane_bandit.bandit_call, lane_balance.lane_utilization, lane_balance.config._cfg_get
lane_bandit.bandit_call = lambda *a, **k: (_bandit_hits.append(1), {"text": "b", "lane": "gemini", "use_name": "g"})[1]
lane_balance.lane_utilization = lambda: {"lanes": []}                  # keep the post-bandit path trivial (no viable → error)
lane_balance.config._cfg_get = lambda s, k, d=None: ("on" if (s, k) == ("advisor", "lane_bandit") else _orig_cfg(s, k, d))
lane_balance.delegate("t", intent="myintent", schema={"type": "object"})
fails += ck("Part2: delegate WITH schema skips the text-only bandit", not _bandit_hits)
lane_balance.delegate("t", intent="myintent")                         # no schema → bandit path is used
fails += ck("Part2: delegate WITHOUT schema uses the bandit", bool(_bandit_hits))
lane_bandit.bandit_call, lane_balance.lane_utilization, lane_balance.config._cfg_get = _orig_bandit, _orig_util, _orig_cfg

print("\n-- (prompt_for) the LANE path delivers prompt_for(KEY) to adapters.call, never the raw task KEY (guards lane_balance.py:953) --")
# whole_job hands bulk_delegate a list of task KEYS (job ids) + prompt_for(key)->the real prompt + task_key(key)->key,
# so it can pair results back by meaning. The LANE runner (_attempt_on_lane) MUST resolve prompt_for(key) before
# adapters.call, exactly as the pinned-API runner (_run_task_on_api) already does. The regression this guards: the lane
# path sent the raw KEY as the prompt, so a job id "rev-2" reached the model verbatim and it answered "clarify rev-2"
# instead of doing the task. Reset to a clean two-good-lane world (earlier blocks mutated lanes/reserved/cooling).
lane_catalog.arms = lambda flt=None: [("gemini", "g-high"), ("codex", "gpt-5.5")]
lane_catalog.lane_provider = lambda l: {"gemini": "gemini", "codex": "openai"}.get(l)
lane_bandit.arm_stats = lambda intent: {("gemini", "g-high"): {"winrate": 1.0, "trials": 2},
                                        ("codex", "gpt-5.5"): {"winrate": 1.0, "trials": 2}}
lane_economics.prompt_lane_reserved = lambda lane: False
adapters._lane_cooling = lambda ln: False
_KEYS = ["k-alpha", "k-beta", "k-gamma"]                              # the caller's task KEYS (stand in for whole_job's job ids)
_P4K = {"k-alpha": "PROMPT-ALPHA", "k-beta": "PROMPT-BETA", "k-gamma": "PROMPT-GAMMA"}   # key -> the REAL prompt
_rec.calls.clear()
res_pf = lane_balance.bulk_delegate(_KEYS, "myintent", prompt_for=lambda k: _P4K[k],
                                    task_key=lambda k: k, return_keyed=True)
_sent = {c["prompt"] for c in _rec.calls}
fails += ck("(prompt_for) every prompt reaching adapters.call is a RESOLVED prompt, and no raw KEY leaks through",
            _sent == set(_P4K.values()) and not (_sent & set(_KEYS)))     # exact set-equality — the delivered strings ARE the resolved prompts
# and the RIGHT prompt reached the RIGHT key: the recorder echoes 'ans::<model>::<prompt>', so the last ::-field is the
# exact prompt that served this key. Exact equality (parsed field), not a substring/meaning check.
fails += ck("(prompt_for) return_keyed pairs each key's row to ITS OWN resolved prompt (no cross-pairing)",
            all((res_pf[k].get("text") or "").split("::")[-1] == _P4K[k] for k in _KEYS))

print(f"\n{'[FAIL]' if fails else 'OK'} test_bulk_delegate: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
