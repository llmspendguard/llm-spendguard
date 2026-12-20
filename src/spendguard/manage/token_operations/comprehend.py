"""`spendguard comprehend` — fan a CORPUS of files across the $0 subscription lanes for comprehension /
doc-mining / gap-analysis, INSTEAD of spawning Claude-only sub-agents.

WHY THIS EXISTS (the biggest cost leak in agentic coding). An Agent-tool sub-agent doing comprehension runs
ONLY on the Anthropic plan: it bills the Max plan, hits weekly overage, and cannot touch the codex / gemini /
zai plans. The SAME comprehension, expressed as a spendguard-gated fan of one task per file, is $0 on another
subscription and drains the exhausted Claude lane not at all. `lane_balance.bulk_delegate` already does the
durable, quota-aware, tail-hedged fan (excluding a lane that is cooling or out of quota); this wraps it with
corpus loading, an estimate-first pre-flight, and per-file aggregation. See the `spendguard doctor` overage
nudge and the install-rule doctrine that point here.

DISCIPLINES (inherited, non-negotiable):
  • WHOLE evidence — each file is read and analysed in FULL; a file too large for one task is CHUNKED into
    contiguous parts (CONTAINMENT, never a silent cut), and every part is analysed, so nothing a judgement
    reads is dropped.
  • ESTIMATE-FIRST — the default is a ZERO-SPEND estimate built from the corpus's REAL measured size (never
    invented token counts); `--run` executes and refuses over `--budget-usd`.
  • RUN UNDER THE GATE — the run path fails closed if the interpreter is not gated.
  • CHUNK-never-single-shot — the fan ALWAYS runs against a resumable checkpoint (auto by default), so a crash
    mid-corpus resumes instead of re-paying, and the per-file outputs are never held in a single copy.
  • ATTRIBUTED — every call is tagged with the caller's `intent`, so the spend records under the right job.
"""

from ...capability_cli_parsing import add_registered_cli_argument
import glob as _glob
import hashlib
import json as _json
import os
import re

from ... import calls, config, lane_balance, lane_catalog, pricing, provider_tokens
from ..admission import resolve_lane_refusal_record, resolve_preview_max

# Per-task evidence ceiling (chars). A file larger than this is split into contiguous parts — contained, never
# cut. ~200k chars ≈ 50k tokens, comfortably inside a 1M-context model, so in practice most files are one task.
_DEFAULT_MAX_CHARS = 200_000
_DEFAULT_QUESTION = ("Read the file below and extract its key points, decisions, and any gaps, risks, or "
                     "inconsistencies. Be specific and cite the relevant lines.")
_QUESTION_PREVIEW_CHARS = 80
_COMPREHEND_PROMPT_TEMPLATE = "{question}\n\n--- FILE: {label} ---\n{chunk}"


def _comprehend_template_identity(question):
    """Bind the gate to the actual prompt format and normalized question."""
    digest = lambda value: hashlib.sha256(value.encode("utf-8")).hexdigest()
    return digest(_COMPREHEND_PROMPT_TEMPLATE), digest(_COMPREHEND_PROMPT_TEMPLATE + "\0" + question)


def resolve_files(patterns):
    """Every existing FILE named by `patterns` (globs expanded with `**` recursion, exact paths kept, de-duped,
    sorted). A pattern that matches nothing is simply absent from the result — the caller reports that, so a
    typo'd glob never silently looks like an empty corpus success."""
    seen, out = set(), []
    for pat in patterns:
        p = os.path.expanduser(pat)
        matches = _glob.glob(p, recursive=True)
        if not matches and os.path.exists(p):
            matches = [p]
        for m in sorted(matches):
            rp = os.path.abspath(m)
            if os.path.isfile(m) and rp not in seen:
                seen.add(rp)
                out.append(m)
    return out


def chunk_contained(text, max_chars):
    """Split `text` into contiguous parts each <= max_chars, preferring a newline boundary so a part is never
    cut mid-line. CONTAINMENT, not truncation: every character lands in exactly one part and nothing is
    dropped — the sanctioned way to handle evidence too large for one call (chunk, never cut)."""
    if len(text) <= max_chars:
        return [text]
    parts, i = [], 0
    while i < len(text):
        end = min(i + max_chars, len(text))
        if end < len(text):
            nl = text.rfind("\n", i, end)
            if nl > i:
                end = nl + 1
        parts.append(text[i:end])
        i = end
    return parts


def build_tasks(files, question, max_chars=_DEFAULT_MAX_CHARS):
    """One task per file, or per contiguous chunk of a file too large for `max_chars`. Each task carries the
    WHOLE chunk as evidence plus the question. Returns a list of dicts:
    {key, file, part, parts, prompt|None, chars, error?}. An unreadable file becomes an error task (surfaced,
    never a silent omission)."""
    tasks = []
    for f in files:
        try:
            with open(f, errors="replace") as fh:
                text = fh.read()
        except OSError as e:
            tasks.append({"key": f, "file": f, "part": 1, "parts": 1, "prompt": None, "chars": 0,
                          "error": f"{type(e).__name__}: {str(e)[:80]}"})
            continue
        parts = chunk_contained(text, max_chars)
        for i, chunk in enumerate(parts):
            label = f"{f}  (part {i + 1}/{len(parts)})" if len(parts) > 1 else f
            prompt = _COMPREHEND_PROMPT_TEMPLATE.format(question=question, label=label, chunk=chunk)
            tasks.append({"key": (f"{f}#{i + 1}" if len(parts) > 1 else f), "file": f, "part": i + 1,
                          "parts": len(parts), "prompt": prompt, "chars": len(chunk)})
    return tasks


def default_checkpoint(intent):
    """A STABLE per-intent checkpoint path under ~/.spendguard/comprehend. Stable (not timestamped) so re-running
    the same intent RESUMES — bulk_delegate keys resume by content hash, so files already analysed are not
    re-paid and a crash mid-corpus never loses the outputs already gathered. This jsonl is the DURABLE primary
    copy of the results; any `--out` export is derived from it. The intent is sanitised to a safe filename
    (mechanical character substitution — a filename transform, not a decision about meaning)."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", intent) or "comprehend"
    d = config.HOME / "comprehend"
    d.mkdir(parents=True, exist_ok=True)
    return str(d / f"{safe}.jsonl")


def estimate_corpus(tasks, model, intent):
    """ZERO-SPEND cost ceiling from the complete prompts in provider-native token units.

    Output tokens describe the workload (measured intent p99, caller declaration, or configured nominal), so
    changing the pricing model cannot silently replace expected work with that model's published output ceiling.
    Catalog pricing is applied only after both token axes are resolved.
    """
    live = [t for t in tasks if t.get("prompt")]
    in_tok = sum(provider_tokens.count_text(t["prompt"], model=model) for t in live)
    per_out, basis = lane_balance.resolve_bulk_output_token_estimate(intent)
    # cost_or_unpriced returns 0.0 (and RECORDS the model as unpriced) ONLY for an unpriced model / bad args
    # (KeyError/TypeError/ValueError). A deliberate stop — EstimateNotGrounded, SpendGateRefused — PROPAGATES
    # through it: a refusal must never be downgraded to a $0 ceiling that would wave the budget check through.
    total = pricing.cost_or_unpriced(model, in_tok, per_out * len(live), batch=False)
    return {"model": model, "tasks": len(live), "in_tok": in_tok, "out_tok_per_task": per_out,
            "out_basis": basis, "est_usd_ceiling": round(total, 4)}


def _aggregate(tasks, keyed):
    """Fold the per-task rows back onto their files, in part order. Returns {file: {parts, text, lanes, billed,
    errors}} — `text` is the parts joined, `lanes` the distinct lanes that served it, `billed` whether any part
    fell back to the metered API, `errors` any parts that failed."""
    by_file = {}
    for t in tasks:
        if not t.get("prompt"):
            by_file.setdefault(t["file"], {"parts": 0, "text": "", "lanes": [], "billed": False,
                                           "errors": [t.get("error", "unreadable")]})
            continue
        row = keyed.get(t["key"]) or {}
        agg = by_file.setdefault(t["file"], {"parts": 0, "text": "", "lanes": [], "billed": False, "errors": []})
        agg["parts"] += 1
        piece = row.get("text") or ""
        agg["text"] += (("\n\n" if agg["text"] else "") + piece)
        lane = row.get("lane")
        if lane and lane not in agg["lanes"]:
            agg["lanes"].append(lane)
        if row.get("billed"):
            agg["billed"] = True
        if row.get("error"):
            agg["errors"].append(f"part {t['part']}: {row['error']}")
    return by_file


def _comprehend_input_files(patterns, items, intent):
    """Resolve alternative corpus sources without expanding explicit item identities as globs."""
    if not intent:
        raise ValueError("intent is required")
    if items is not None and patterns:
        raise ValueError("items and patterns are alternative input sources")
    if items is not None:
        return list(dict.fromkeys(os.path.expanduser(os.fspath(item)) for item in items))
    return resolve_files(patterns or [])


def _comprehend_vendor_lanes(lanes, vendors, panel):
    """Constrain registered lane identities by an explicit provider set; never widen an empty match."""
    if vendors is None and not panel:
        return lanes
    selected_lanes = list(lanes) if lanes is not None else lane_catalog.lanes()
    if vendors is not None:
        vendor_set = set(vendors)
        known_vendors = {lane_catalog.lane_provider(lane) for lane in lane_catalog.lanes()}
        if vendor_set - known_vendors:
            raise ValueError(f"unknown lane vendors: {sorted(vendor_set - known_vendors)}")
        selected_lanes = [lane for lane in selected_lanes if lane_catalog.lane_provider(lane) in vendor_set]
    if (vendors is not None or panel) and not selected_lanes:
        raise ValueError("no lanes match the requested vendor/lane set")
    return selected_lanes


def _comprehend_panel_tasks(tasks, selected_lanes):
    """Expand every whole-evidence task into the existing provider-pinned matrix shape."""
    panel_models = {}
    for lane in selected_lanes:
        provider = lane_catalog.lane_provider(lane)
        base_model = lane_catalog.configured_base(lane)
        if not provider or not base_model:
            raise ValueError(f"panel lane has no configured provider/model: {lane}")
        panel_models[provider] = f"{provider}:{base_model}"
    matrix = [{**task, "key": f"{task['key']}@{provider}", "reviewer": provider,
               "review_model": review_model}
              for task in tasks for provider, review_model in panel_models.items()]
    return matrix, panel_models


def _comprehend_review_estimate(tasks, model, intent, panel_models):
    """Price every selected review using its configured model rather than a single proxy model."""
    est = estimate_corpus(tasks, model, intent)
    if panel_models:
        reviewers = [estimate_corpus([t for t in tasks if t["reviewer"] == provider], review_model, intent)
                     for provider, review_model in panel_models.items()]
        est = {**est, "reviewers": reviewers,
               "est_usd_ceiling": round(sum(row["est_usd_ceiling"] for row in reviewers), 4)}
    return est


def _comprehend_dispatch_tasks(live, intent, selected_lanes, checkpoint, refuse_billed, panel, model,
                               lanes_or_default=False, settled_result_callback=None, gate_sig=None,
                               template_id=None, template_version=None, eval_model=None):
    """Share the durable governed bulk fan for ordinary tasks and provider-pinned panel votes."""
    controls = {"intent": intent, "lanes": selected_lanes, "checkpoint": checkpoint,
                "return_keyed": True, "refuse_billed": refuse_billed,
                "lanes_or_default": lanes_or_default, "settled_result_callback": settled_result_callback,
                "gate_sig": gate_sig, "template_id": template_id, "template_version": template_version,
                "eval_model": eval_model}
    if panel:
        return lane_balance.bulk_delegate(live, **controls, model_for=lambda task: task["review_model"],
                                          prompt_for=lambda task: task["prompt"], task_key=lambda task: task["key"])
    return lane_balance.bulk_delegate([t["prompt"] for t in live], **controls, pinned_model=model,
                                      task_key=[t["key"] for t in live])


def _append_comprehend_output_record(output_path, record):
    """Append and durably flush one completed verdict or named gap to the explicit output journal."""
    output_directory = os.path.dirname(output_path)
    if output_directory:
        os.makedirs(output_directory, exist_ok=True)
    with open(output_path, "a") as output_stream:
        output_stream.write(_json.dumps(record, sort_keys=True) + "\n")
        output_stream.flush()
        os.fsync(output_stream.fileno())


def _comprehend_aggregate_reviews(tasks, rows, panel_models):
    """Retain each reviewer's ordered chunk results alongside the existing per-file aggregate."""
    by_file = _aggregate(tasks, rows)
    if panel_models:
        for file, aggregate in by_file.items():
            aggregate["reviews"] = {provider: _aggregate(
                [task for task in tasks if task["file"] == file and task["reviewer"] == provider], rows)[file]
                for provider in panel_models}
    return by_file


def comprehend_corpus(patterns=None, intent=None, question=None, model=None, run=False, budget_usd=None, lanes=None,
                      max_chars=_DEFAULT_MAX_CHARS, checkpoint=None, refuse_billed=False,
                      items=None, vendors=None, panel=False, out=None, lanes_or_default=False,
                      gate=False, gate_sig=None, quality_bar=None, eval_model=None, gate_estimate=False):
    """Fan the corpus across the $0 lanes and aggregate per file. Default (run=False) is a ZERO-SPEND estimate.

    `intent` is the job-type label every call records under (required — attribution is the core mission).
    `lanes` optionally confines the fan to an explicit lane subset (e.g. ["codex", "gemini"] to keep it off a
    protected lane); None lets bulk_delegate use every eligible idle lane, which already excludes a lane that is
    out of quota. `checkpoint` is the resumable results jsonl — when None on a run, a STABLE per-intent path is
    used, so the fan is durable/resumable by default. `run=True` FAILS CLOSED if the interpreter is not gated,
    and refuses if the estimate exceeds `budget_usd`.

    `items` is an explicit list of literal file identities (no glob expansion), alternative to `patterns`.
    Every item is read whole or contained in contiguous chunks; missing identities are reported as unreadable.
    `vendors` confines the existing lane set by its registered provider identity; an empty intersection refuses.
    `panel` reviews every item/chunk with every selected vendor's configured lane model, using the existing
    provider-pinned bulk matrix. Results retain separate `reviews` per vendor, and the estimate prices all votes.
    `intent` remains required at runtime when patterns are omitted for the items input surface."""
    files = _comprehend_input_files(patterns, items, intent)
    if question is not None and not question.strip():
        raise ValueError("question must not be empty or whitespace")
    question = (_DEFAULT_QUESTION if question is None else question).replace("\r\n", "\n").strip()
    template_id, template_version = _comprehend_template_identity(question)
    estimate_model = model or config.advisor_model()
    selected_lanes = _comprehend_vendor_lanes(lanes, vendors, panel)
    tasks = build_tasks(files, question, max_chars=max_chars)
    panel_models = {}
    if panel:
        tasks, panel_models = _comprehend_panel_tasks(tasks, selected_lanes)
    live = [t for t in tasks if t.get("prompt")]
    unreadable = [t for t in tasks if not t.get("prompt")]
    est = _comprehend_review_estimate(tasks, estimate_model, intent, panel_models)
    base = {"files": len(files), "tasks": len(live), "unreadable": [t["file"] for t in unreadable],
            "estimate": est, "intent": intent, "model": model, "question": question}
    if not files:
        return {**base, "error": "no files matched the given patterns"}
    if (run or gate) and budget_usd is not None and est["est_usd_ceiling"] > float(budget_usd):
        return {**base, "ran": False, "refused": f"estimate ceiling ${est['est_usd_ceiling']:.4f} exceeds "
                f"--budget-usd ${float(budget_usd):.4f}"}
    if gate:
        if not live:
            return {**base, "ran": False, "error": "no readable files to analyse"}
        controls = {"lanes": selected_lanes, "refuse_billed": refuse_billed, "quality_bar": quality_bar,
                    "eval_model": eval_model, "template_id": template_id, "template_version": template_version}
        if panel:
            controls.update(model_for=lambda task: task["review_model"], prompt_for=lambda task: task["prompt"])
            gate_tasks = live
        else:
            controls["pinned_model"] = model
            gate_tasks = [task["prompt"] for task in live]
        if not gate_estimate:
            import spendguard
            spendguard.require()
        runner = lane_balance.lane_bulk_gate_plan if gate_estimate else lane_balance.lane_bulk_gate_workflow
        return {**base, "ran": not gate_estimate, "gate": runner(gate_tasks, intent, **controls)}
    if not run:
        return {**base, "ran": False, "note": "estimate only — re-run with run=True (CLI: --run) to fan across "
                "the $0 lanes under the gate."}

    import spendguard
    spendguard.require()                       # fail closed — the fan spends (a lane miss falls back to metered)
    if not live:
        return {**base, "ran": False, "error": "no readable files to analyse"}

    if not checkpoint:                         # durable + resumable by default (chunk-never-single-shot): each
        checkpoint = default_checkpoint(intent)  # result is appended before the next chunk, so a crash resumes
    completed_keys = set()

    def persist_completed_comprehend_verdict(index, row):
        task = live[index]
        completed_keys.add(task["key"])
        if out:
            _append_comprehend_output_record(out, {"kind": "verdict", "key": task["key"], "file": task["file"],
                                                    "part": task["part"], "parts": task["parts"], "result": row})

    try:
        with config.scoped_intent_cap(intent, budget_usd), calls.context(intent=intent):
            keyed = _comprehend_dispatch_tasks(live, intent, selected_lanes, checkpoint, refuse_billed, panel, model,
                                               lanes_or_default=lanes_or_default,
                                               settled_result_callback=persist_completed_comprehend_verdict,
                                               gate_sig=gate_sig, template_id=template_id,
                                               template_version=template_version, eval_model=eval_model)
    except Exception as dispatch_error:
        unfinished = [task["key"] for task in live if task["key"] not in completed_keys]
        if out:
            _append_comprehend_output_record(out, {"kind": "gap", "reason": type(dispatch_error).__name__,
                                                    "unfinished": unfinished})
        raise
    rows = keyed if isinstance(keyed, dict) else {}
    # Early fan refusals can return before the coordinator invokes its settlement callback.
    for index, task in enumerate(live):
        if task["key"] not in completed_keys and task["key"] in rows:
            persist_completed_comprehend_verdict(index, rows[task["key"]])
    by_file = _comprehend_aggregate_reviews(tasks, rows, panel_models)
    served = sum(1 for v in rows.values() if isinstance(v, dict) and v.get("text"))
    refusals = {}
    for task in live:
        row = rows.get(task["key"]) or {}
        if not row.get("text"):
            reason = row.get("reason") or "missing_result"
            summary = refusals.setdefault(reason, {"count": 0, "example": task["key"],
                                                    "detail": row.get("error") or reason})
            summary["count"] += 1
    billed = [f for f, a in by_file.items() if a["billed"]]
    return {**base, "ran": True, "served": served, "results": by_file,
            "billed_files": billed, "checkpoint": checkpoint, "refusals": refusals}


def cmd(argv=None):
    """`spendguard comprehend <globs…> --intent <job> [--question Q] [--run] [--budget-usd X] [--lanes a,b]
    [--max-chars N] [--model M] [--checkpoint P] [--out results.jsonl]`. Estimate-first: no --run prints the
    zero-spend estimate; --run fans across the $0 lanes against a resumable checkpoint."""
    import argparse
    import sys
    argv = list(sys.argv[2:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog="spendguard comprehend", description="fan a corpus across the $0 lanes")
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/patterns')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--intent')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--question')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--run')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--budget-usd', type=float)
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--refuse-billed')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--lanes')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--lanes-or-default')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--items')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--vendors')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--panel')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--max-chars', type=int, default=_DEFAULT_MAX_CHARS, help=f'per-task evidence ceiling; larger files are chunked, never cut (default {_DEFAULT_MAX_CHARS})')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--model')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--checkpoint')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--out')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--gate')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--gate-sig')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--quality-bar')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--eval-model')
    add_registered_cli_argument(ap, 'comprehend/comprehend.cmd/ap/--estimate')
    a = ap.parse_args(argv)
    if a.question is not None and not a.question.strip():
        ap.error("--question must not be empty or whitespace")
    if bool(a.patterns) == (a.items is not None):
        ap.error("supply either file/glob patterns or --items")
    if a.estimate and a.run and not a.gate:
        ap.error("--estimate and --run are incompatible without --gate")
    lanes = [x.strip() for x in a.lanes.split(",") if x.strip()] if a.lanes else None
    vendors = [x.strip() for x in a.vendors.split(",") if x.strip()] if a.vendors is not None else None
    try:
        res = comprehend_corpus(a.patterns, intent=a.intent, question=a.question, model=a.model, run=a.run,
                                budget_usd=a.budget_usd, lanes=lanes, max_chars=a.max_chars, checkpoint=a.checkpoint,
                                refuse_billed=a.refuse_billed, items=a.items, vendors=vendors, panel=a.panel,
                                out=a.out, lanes_or_default=a.lanes_or_default, gate=a.gate, gate_sig=a.gate_sig,
                                quality_bar=a.quality_bar, eval_model=a.eval_model, gate_estimate=a.estimate)
    except Exception as error:
        if not a.gate:
            raise
        record, code = resolve_lane_refusal_record(
            error, intent=a.intent, count=getattr(error, "count", None),
            threshold=resolve_preview_max(), signature=getattr(error, "signature", None),
            gate_status_reason=getattr(error, "gate_status", {}).get("reason"))
        print(_json.dumps(record))
        print(str(error), file=sys.stderr)
        return code
    est = res["estimate"]
    print(f"comprehend — {res['files']} file(s) → {res['tasks']} task(s), estimate model {est['model']} · "
          f"estimate ceiling ${est['est_usd_ceiling']:.4f} "
          f"(~{est['in_tok']} in tok, {est['out_tok_per_task']}/task out, basis={est['out_basis']})")
    if "question" in res:
        print(f"  question: {res['question'][:_QUESTION_PREVIEW_CHARS]}")
    if res.get("unreadable"):
        print(f"  ⚠ {len(res['unreadable'])} unreadable file(s): {', '.join(res['unreadable'][:5])}")
    if res.get("error"):
        print(f"  🔴 {res['error']}")
        return 2
    if res.get("refused"):
        print(f"  🔴 REFUSED — {res['refused']}")
        return 2
    if "gate" in res:
        print(_json.dumps(res["gate"]))
        return 0
    if not a.run:
        print("  ESTIMATE ONLY — re-run with --run to fan across the $0 lanes (drains the exhausted Claude plan "
              "not at all; a lane miss falls back to that provider's metered API).")
        return 0
    lanes_used = sorted({ln for agg in res["results"].values() for ln in agg["lanes"]})
    print(f"  fanned {res['served']}/{res['tasks']} served · lanes: {', '.join(lanes_used) or '(none)'} · "
          f"billed (metered-fallback) file(s): {len(res['billed_files'])}")
    for reason, summary in res.get("refusals", {}).items():
        print(f"  {reason}: {summary['count']} task(s); example {summary['example']}: {summary['detail']}")
    print(f"  durable results (resumable) → {res['checkpoint']}")
    if a.out:
        print(f"  also journaled per-item results → {a.out}")
    return 0 if res["served"] else 2
