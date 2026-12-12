"""Unified agentic recall (conv.classify_evidence) — the no-silent-drops guard.

The twin of resolve(): one recorded Haiku pass that BOTH reconcile (cost_lesson) and the realtime reconstruction
(spend_evidence + kind) consume, replacing the per-path keyword pre-filters (_SIG / history._SIGNAL / _RT_TELL) that
decided relevance BY REGEX and silently dropped evidence. These tests lock in:
  • spend evidence phrased with NO problem-topic keyword (no fix/bug/cancel/wrong) is still caught + classified —
    the exact failure the old keyword filters caused,
  • a chunk with ZERO cost-domain signal is skipped DETERMINISTICALLY (never sent to the LLM),
  • the LLM decides meaning (mocked here) — the regex only does a broad cost-domain candidate cut,
  • results are RECORDED → a re-run (and the other consumer) reads the cache free,
  • estimate-first: run=False spends nothing.

Offline, isolated home, zero real spend (the LLM call is mocked).
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-classify-evidence-")
import os, sys, tempfile, json

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-ev-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from _script_checks import record_script_check  # noqa: E402

from spendguard import conv
import spendguard.adapters as adapters

fails = []
# MOCK the LLM (offline): classify from chunk content so we test the WIRING (candidate cut → LLM → parse → record),
# not a real model. spend_evidence iff a $/token shape is present; cost_lesson iff a decision phrase is present.
CALLS = {"n": 0, "seen": 0}
def mock_call(model, body, max_tokens=None, system=None, **kw):
    CALLS["n"] += 1
    items = []
    for ln in body.splitlines():
        if ":" not in ln:
            continue
        idx, txt = ln.split(":", 1)
        try: i = int(idx.strip())
        except ValueError: continue
        CALLS["seen"] += 1
        t = txt.lower()
        spend = ("$" in txt) or ("tokens" in t) or (" in /" in t)
        items.append({"i": i, "spend_evidence": spend, "kind": "realtime" if spend else "none",
                      "cost_lesson": ("don't cancel" in t or "lesson" in t or "estimate first" in t)})
    return {"text": json.dumps({"items": items})}
adapters.call = mock_call

# ── 1. spend evidence WITHOUT any problem-topic keyword (the old _SIG/_RT_TELL would have dropped this) ──
chunks = [
    {"id": "a", "text": "the sharded runner printed $213.75 for 24000 requests"},   # spend $, no fix/bug/cancel word
    {"id": "b", "text": "we should refactor the parser for clarity sometime"},       # ZERO cost-domain signal
    {"id": "c", "text": "lesson: don't cancel a running batch — completed requests still bill"},  # cost lesson, no $
]
res = conv.classify_evidence(chunks, run=True)
record_script_check(fails, "spend evidence w/o topic keyword caught + classed realtime (NO silent drop)",
   res["a"]["spend_evidence"] is True and res["a"]["kind"] == "realtime")
record_script_check(fails, "cost-free prose skipped DETERMINISTICALLY (never reached the LLM)",
   res["b"] == conv._NONE_EV and CALLS["seen"] == 2)        # only a + c were candidates → only 2 items hit the mock
record_script_check(fails, "cost lesson caught (feeds reconcile-insights) even with no $/token",
   res["c"]["cost_lesson"] is True)

# ── 2. RECORDED: a re-run reads the cache, no new LLM call (both consumers read free) ──
n_before = CALLS["n"]
res2 = conv.classify_evidence(chunks, run=True)
record_script_check(fails, "re-run reads recorded cache — zero new LLM calls",
   CALLS["n"] == n_before and res2["a"]["spend_evidence"] is True and res2["c"]["cost_lesson"] is True)

# ── 3. estimate-first: run=False spends nothing ──
CALLS["n"] = 0
out = conv.classify_evidence([{"id": "d", "text": "that run cost $9.00"}], run=False)
record_script_check(fails, "estimate-first: run=False makes ZERO LLM calls", CALLS["n"] == 0)

# ── 4. the candidate cut is broad cost-DOMAIN, not problem-topic (anti-regression) ──
record_script_check(fails, "broad cut: a bare '$5.50' is a candidate", bool(conv._EVIDENCE_CANDIDATE.search("it was $5.50")))
record_script_check(fails, "broad cut: 'cancelled the batch' is a candidate (lesson recall)", bool(conv._EVIDENCE_CANDIDATE.search("cancelled the batch")))
record_script_check(fails, "broad cut: pure prose is NOT a candidate", not conv._EVIDENCE_CANDIDATE.search("let us refactor the parser"))

# ── 5. EVIDENCE SENT WHOLE: a chunk's spend signal in the TAIL (past the old 600-char head cut) is still seen ──
#     session_chunks emits up to 14000-char chunks; the old (c["text"])[:600] fed the classifier only the head, so
#     a run cost printed late in a chunk was invisible. The $ shape here sits ~5000 chars in — well past 600.
LONG_TAIL = ("boarding notes and prose " * 220) + " and finally the sharded runner printed $4,210.50 for 500000 tokens"
assert len(LONG_TAIL) > 5000
res5 = conv.classify_evidence([{"id": "tail", "text": LONG_TAIL}], run=True)
record_script_check(fails, "spend evidence in the chunk TAIL (past the old 600 cut) is classified — whole chunk reached the LLM",
   res5["tail"]["spend_evidence"] is True)

# ── 6. COST RAIL: whole chunks are PACKED by char budget, never cut; no chunk split across batches ──
packed = conv._pack_by_char_budget(
    [{"id": str(i), "text": "x" * 10000} for i in range(5)], conv._RECALL_BATCH_CHARS, 20)
record_script_check(fails, "every chunk kept WHOLE (no 'text' is shorter than its 10000 chars)",
   all(len(it["text"]) == 10000 for b in packed for it in b))
record_script_check(fails, "each batch stays within the char budget (packing, not a fixed count of 20)",
   all(sum(len(it["text"]) for it in b) <= conv._RECALL_BATCH_CHARS or len(b) == 1 for b in packed))
_oversize = conv._pack_by_char_budget([{"id": "big", "text": "y" * 99999}], conv._RECALL_BATCH_CHARS, 20)
record_script_check(fails, "a single chunk larger than the budget still goes ALONE, un-sliced (never truncated)",
   len(_oversize) == 1 and len(_oversize[0]) == 1 and len(_oversize[0][0]["text"]) == 99999)

print(("[OK]" if not fails else "[FAIL]") + " classify-evidence: %d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
