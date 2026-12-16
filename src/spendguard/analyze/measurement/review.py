"""Layer 2 — practice REVIEW: was the LLM use good AND smart, not just what it cost.

Output-correctness (reconstruct) ≠ approach-quality. A correct answer produced wastefully — 1-item/req,
bloated prompt, the wrong model, uncapped max_tokens — is still wasted money. review assembles a CONTEXT
BUNDLE per (intent, model): the conversation frame (what the chat said about this work — the before/why
and after/outcome), the representative prompt, the token RATIO (the packing/cap tell), the cost shape,
and the reconstructed quality. The reasoner judges smart-vs-wasteful and emits CONDITIONAL, context-rich
insights — IF {task_class/regime/output_shape} THEN {action} BECAUSE {mechanism}, with a quality_basis —
so each learning is reusable and (when scrubbed) shareable. Caged (spendguard:review), estimate-first.
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors

from ...capability_cli_parsing import add_registered_cli_argument
from ... import learn, config, pricing
from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
from spendguard.store.call_corpus import decompress_retained_text

META = "spendguard"
_OUT = 1600
_SYS = (
    "You audit how a team USED LLMs — not just cost, but whether the approach was smart. For each "
    "(intent, model) bundle you get: cost/job, reconstructed quality (good%), the avg input/output token "
    "ratio, a representative prompt+output, and notes the team's chat made about this work. Judge what was "
    "smart, what was WASTEFUL (1-item/req when output is tiny, bloated prompt, over-powered model for the "
    "quality achieved, uncapped tokens), and the smarter alternative. Output STRICT JSON and nothing else: "
    'a list of AT MOST 8 objects {"intent": str|null, "task_class": "classification|extraction|generation|'
    'judging|embedding|reasoning", "regime": "bulk|interactive", "output_shape": "short-structured|short-text'
    '|long-form", "condition": "IF ...", "action": "THEN ...", "mechanism": "BECAUSE ...", "lesson": "one line", '
    '"quality_basis": "judged|used|unverified", "confidence": 0..1, "evidence": "the number/snippet behind it"}. '
    "Tie cost claims to quality — a cheaper model is only better if quality holds; say 'unverified' when good% "
    "is unknown. Keep lessons under 220 chars. No code fences.")


def _token_ratio(intent, model, n=8):
    with config.ledger_op('callio', _call_corpus_accessors.resolve__ensure_callio_schema) as ledger_read_handle:
        rows = ledger_read_handle.execute(
            "SELECT prompt, output, out_tok FROM call_io WHERE intent IS ? AND model=? LIMIT ?",
            (intent, model, n)).fetchall()
    if not rows:
        return None
    rows = [(decompress_retained_text(prompt), decompress_retained_text(output), out_tok)
            for prompt, output, out_tok in rows]
    ins = [_execution_accessors.resolve__count_tokens(p or "", model) for p, o, ot in rows]
    outs = [(ot or _execution_accessors.resolve__count_tokens(o or "", model)) for p, o, ot in rows]
    return dict(avg_in=sum(ins) // len(ins), avg_out=max(1, sum(outs) // len(outs)),
                prompt=rows[0][0] or "", output=rows[0][1] or "")


def _conversation_for(intent):
    """conversation_event labels linked (comments_on) to this intent's runs — the before/after frame."""
    if not intent:
        return []
    with learn.insights_ledger_op() as ledger_read_handle:
        rows = ledger_read_handle.execute(
            "SELECT DISTINCT n.label FROM graph_nodes n JOIN graph_edges e ON n.id=e.src "
            "JOIN graph_nodes r ON e.dst=r.id WHERE e.rel='comments_on' AND r.type='run' "
            "AND json_extract(r.attrs,'$.intent')=? LIMIT 6", (intent,)).fetchall()
    return [r[0] for r in rows]


def _conf(v, default=0.5):
    """A confidence returned as null, "high" or "" is UNSTATED, not a crash.

    float(None) raises TypeError and float("high") raises ValueError, and `.get(k, 0.5)` does not help:
    its default fires only when the KEY IS ABSENT, so an explicit null still reaches float(). One badly
    typed field aborted the whole insight pass, discarding every lesson after it in a batch already paid
    for."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return min(1.0, max(0.0, f))


def _bundles(top=10):
    """Top (intent, model) combos by cost, each with cost + quality + token-ratio + a sample + chat notes."""
    rates = _call_corpus_accessors.resolve_good_rates()
    out = []
    for intent, model, jobs, cost, good, bad in sorted(_call_corpus_accessors.resolve_calls_cost_summary(), key=lambda r: -(r[3] or 0)):
        tr = _token_ratio(None if intent == "(none)" else intent, model)
        if not tr or not (tr["prompt"] or "").strip():   # need the prompt to assess approach (skips empty/anthropic)
            continue
        # THE SAME TRANSLATION AS THE LINE ABOVE. _token_ratio is passed `None if intent == "(none)"`,
        # and this looked the rate up under the raw DISPLAY label — so every combo whose intent is unset
        # silently found no quality data and showed as unjudged. Two lines apart, one translated.
        gr = rates.get((None if intent == "(none)" else intent, model)) or {}
        out.append(dict(intent=intent, model=model, jobs=jobs, cost=cost or 0,
                        good=gr.get("good_rate"), judged=gr.get("judged", 0), sampled=gr.get("sampled", 0),
                        tr=tr, conv=_conversation_for(None if intent == "(none)" else intent)))
        if len(out) >= top:
            break
    return out


def _bundle_text(b):
    q = (f"good {100*b['good']:.0f}% (judged {b['judged']}/{b['sampled']})") if b["good"] is not None else "UNVERIFIED"
    lines = [f"## {b['intent']} / {b['model']}",
             f"cost: {b['jobs']} jobs, ${b['cost']:.2f} (${b['cost']/max(1,b['jobs']):.2f}/job)",
             f"quality: {q}",
             f"tokens: avg in ~{b['tr']['avg_in']}, out ~{b['tr']['avg_out']} per request",
             f"sample prompt: {b['tr']['prompt'][:240]}",
             f"sample output: {b['tr']['output'][:140]}"]
    if b["conv"]:
        lines.append("chat notes: " + " | ".join(c[:70] for c in b["conv"][:4]))
    return "\n".join(lines)


def review(run=False, top=10):
    model = config.advisor_model()
    bundles = _bundles(top)
    print(f"review — practice audit = {model} (realtime), caged by intent {META}:*")
    if not bundles:
        print("  → no call_io samples to review. Run `spendguard fetch-io` first. 0 spend.")
        return dict(requests=0, cost=0.0)
    body = "\n\n".join(_bundle_text(b) for b in bundles)
    # larger window: reason WITH accumulated, corroborated learnings — esp. quality findings — so a
    # cost-only recommendation (e.g. "use nano") can't contradict what we already proved (nano under-quality).
    prior = learn.insights(min_conf=0.7)
    known = "\n".join(f"- {lesson}" for _i, lesson, _s, _c, _e in prior[:12])
    constraints = (f"\n\nKNOWN PRIOR LEARNINGS — respect these; do NOT recommend anything they contradict "
                   f"(e.g. don't push a cheaper model if quality was already shown insufficient):\n{known}"
                   if known else "")
    prompt = f"Audit these {len(bundles)} (intent, model) usages:\n\n{body}{constraints}"
    in_tok = _execution_accessors.resolve__count_tokens(_SYS + prompt, model)
    cost = pricing.realtime_cost(model, in_tok, _OUT)
    print(f"  {len(bundles)} usage bundles (cost+quality+token-ratio+sample+chat).  ESTIMATE (zero paid calls):")
    print(f"    realtime {model} 1 call · in~{in_tok:,} out≤{_OUT:,} -> ~${cost:.4f}")
    import spendguard.manage.admission.admission_accessors as budget
    print(f"  meta budget: ${config.meta_cap():.2f}/day · spent today ${budget.resolve_meta_spent_today():.4f}")
    if not run:
        from ... import ui; ui.estimate_only(action="run the practice audit", cost=cost)
        return dict(requests=1, in_tok=in_tok, out_tok=_OUT, cost=cost, model=model)

    with _call_corpus_accessors.resolve_calls_context(intent=f"{META}:review"):
        r = _execution_accessors.resolve_call(model, prompt, max_tokens=_OUT, system=_SYS)
    if r["error"]:
        print(f"  ERROR: {r['error']}")
        return dict(error=r["error"])
    added = _persist_review_insight(r["text"])
    print(f"  produced {added} approach-quality insight(s) → learn.insights. Cost ${r['cost']:.4f}.")
    return dict(insights=added, cost=r["cost"], model=model)


def _persist_review_insight(text):
    from ...advisor import _parse_insights
    data = _parse_insights(text)
    if data is None:
        learn.add_insight(None, text.strip()[:500], source="review", confidence=0.4)
        return 1
    added = 0
    for it in data if isinstance(data, list) else []:
        if not isinstance(it, dict) or not it.get("lesson"):
            continue
        ctx = {k: it.get(k) for k in ("task_class", "regime", "output_shape", "condition", "action",
                                      "mechanism", "quality_basis")}
        iid = learn.add_insight(it.get("intent"), str(it["lesson"])[:500],
                                evidence=str(it.get("evidence", ""))[:500], source="review",
                                confidence=_conf(it.get("confidence")), ctx=ctx, status="candidate")
        learn.add_node("insight", str(it["lesson"])[:80],
                       attrs={"source": "review", "task_class": it.get("task_class")}, id=iid)
        if it.get("intent"):
            learn.add_edge(iid, it["intent"], "concerns")
        added += 1
    return added


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="spendguard review")
    add_registered_cli_argument(ap, 'review/review.main/ap/--top', type=int)
    add_registered_cli_argument(ap, 'review/review.main/ap/--run')
    a = ap.parse_args(argv)
    review(run=a.run, top=a.top)
    return 0


_FRESH_INTERVALS = {"weekly": 7 * 86400, "daily": 86400}


def auto_fresh(now=None):
    """#49 — auto-refresh Learnings from recent activity, on the advisor.auto_fresh cadence (off|weekly|daily).
    Runs the SAME caged review as `spendguard review --run` but small (top 3 intents) and only when due
    (state: ~/.spendguard/review_state.json). Bounded by caps.meta like all advisor spend; returns a summary
    dict and NEVER raises (the daily report calls this — a refresh failure must not break the report)."""
    import json, time
    from ... import config
    try:
        mode = str(config._cfg_get("advisor", "auto_fresh", "weekly")).lower()
        import os
        mode = (os.getenv("SPENDGUARD_AUTO_FRESH") or mode).lower()
        interval = _FRESH_INTERVALS.get(mode)
        if not interval:
            return {"skipped": f"auto_fresh={mode}"}
        state_p = config.HOME / "review_state.json"
        try:
            state = json.loads(state_p.read_text())
        except Exception:
            state = {}
        # This is compared with the last refresh persisted by an earlier process.
        now = time.time() if now is None else now
        last = float(state.get("last_fresh", 0))
        if now - last < interval:
            return {"skipped": f"not due (every {mode})", "last_fresh": last}
        _r = review(run=True, top=3)                 # caged (caps.meta), estimate-first inside
        # THE OUTCOME OF A PAID RUN IS READ. This discarded the return value, so a failed review reported
        # nothing and the caller carried on as if it had worked — after the money was spent.
        if isinstance(_r, dict) and _r.get("error"):
            print(f"  review step FAILED: {str(_r['error'])[:120]}")
        state["last_fresh"] = now
        config.update_json(state_p, lambda _d: state, quarantine_unparseable=True)   # rebuildable review state: recover, don't silently report {"ran": true}
        return {"ran": True, "mode": mode}
    except Exception as e:
        return {"error": str(e)[:120]}
