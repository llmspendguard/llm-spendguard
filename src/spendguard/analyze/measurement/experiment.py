"""spendguard experiment — the efficiency A/B/n LAB at the chokepoint.

review DETECTS the opportunity → experiment PROVES the fix (cost ↓ AND the output stays the same) →
apply to the script → report/calls VERIFIES the realized drop. Takes real (prompt, reference-output)
samples for an intent and runs VARIANTS on the SAME inputs through the gate (caged spendguard:experiment,
estimate-first). For each variant it measures cost and OUTPUT-EQUIVALENCE vs the production reference, and
recommends the cheapest variant that preserves the result. A variant only "wins" if it's cheaper AND keeps
the output — never trade quality for cost.

Variants (compose freely, iterate to converge):
  - output-format: append an instruction to make the output terser (fewer output tokens — usually the win).
  - model:         swap to a cheaper model (equivalence check exposes quality loss, e.g. nano).
  - cacheability:  (reported by cache-audit/cache-test) restructure so a ≥min-token static prefix is reused.

The baseline cost is computed from the stored sample (no spend); only the variants make calls.
CLI: `spendguard experiment --intent X [--model M]... [--instruction "..."]... [--n 20] [--run]`.
"""

from ...capability_cli_parsing import add_registered_cli_argument
import json
from ... import calls, config, pricing
from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
from spendguard.store.call_corpus import decompress_retained_text
from ...submit import _count_tokens

META = "spendguard"
KILL_PILOT = 5        # samples in the cheap first stage
KILL_THRESH = 0.5     # kill a variant at pilot if mean output-match is below this (clear loser → stop spending)
_TERSE = ("\n\nOutput ONLY the minimal result (e.g. the JSON / the codes) with NO prose, "
          "explanation, or restated input. Be as terse as possible while keeping the same answer.")


def _base_model(intent):
    """The reference model with the most usable (prompt+output) samples."""
    counts = {}
    with config.ledger_op('callio', _call_corpus_accessors.resolve__ensure_callio_schema) as ledger_read_handle:
        for model, prompt, output in ledger_read_handle.execute(
            "SELECT model, prompt, output FROM call_io WHERE intent IS ? OR intent IS ?",
            (intent, None if intent == "(none)" else intent),
        ):
            if decompress_retained_text(prompt) and decompress_retained_text(output):
                counts[model] = counts.get(model, 0) + 1
    return max(counts, key=counts.get, default=None)


def _samples(intent, base_model, k):
    if k <= 0:
        return []
    rows = []
    with config.ledger_op('callio', _call_corpus_accessors.resolve__ensure_callio_schema) as ledger_read_handle:
        for prompt, output, model in ledger_read_handle.execute(
            "SELECT prompt, output, model FROM call_io WHERE (intent IS ? OR intent IS ?) AND model=?",
            (intent, None if intent == "(none)" else intent, base_model),
        ):
            prompt, output = decompress_retained_text(prompt), decompress_retained_text(output)
            if prompt and output:
                rows.append((prompt, output, model))
                if len(rows) >= k:
                    break
    return rows


from . import equivalence
_flatten = equivalence._flatten          # kept for back-compat (tests)


def _equiv(ref, out, mode="auto", model=None):
    """Score 0..1 from the graded equivalence ladder (see equivalence.grade)."""
    return equivalence.grade(ref, out, mode=mode, model=model)[0]


def _call(model, prompt, effort=None):
    """One realtime measurement call; returns (cost, in_tok, out_tok, text). models.apply_call_params handles each
    model's quirks (tokens param, etc.). The wire OUTPUT BUDGET is the canonical adapters.output_budget(model) — NOT a
    hand-picked cap: it is billed on ACTUAL tokens, so the ceiling is free and never truncates a measured answer. An
    explicit `effort` is resolved through the ONE reasoning home (models.normalize_reasoning) and DROPPED when that
    returns None (a non-reasoning model), never sent as a raw unaccepted literal."""
    from ... import adapters, models
    prov = adapters.provider_for(model)
    key = config.api_key(adapters.PROVIDERS[prov]["key_env"])
    kw = models.apply_call_params(model, {"model": model, "max_tokens": adapters.output_budget(model, vendor=prov),
                                          "messages": [{"role": "user", "content": prompt}]})
    # EFFORT IS A VARIANT AXIS (the third bound, with the output budget + deadline). An explicit effort overrides the
    # family default so an arm tests what it says — resolved through normalize_reasoning (the reasoning home), and
    # DROPPED when that returns None (a non-reasoning model). Measured: reasoning is 91% of an output bill, 92-98% unseen.
    if effort:
        _eff = models.normalize_reasoning(model, effort)
        if _eff is None:
            kw.pop("reasoning_effort", None)
        else:
            kw["reasoning_effort"] = _eff
    if prov == "anthropic":
        import anthropic
        m = anthropic.Anthropic(api_key=key).messages.create(**kw)
        text = "".join(b.text for b in m.content if getattr(b, "type", None) == "text")
        it, ot = m.usage.input_tokens, m.usage.output_tokens
    else:
        from openai import OpenAI
        oc = OpenAI(api_key=key, base_url=adapters.PROVIDERS[prov]["base_url"])
        try:
            m = oc.chat.completions.create(**kw)
        except Exception as e:                          # self-heal a wrong reasoning_effort literal, then retry once
            if models.heal_reasoning(model, kw, e):
                m = oc.chat.completions.create(**kw)
                # The retry SUCCEEDED (an exception here propagates), so the substituted literal is now
                # evidence rather than a guess. heal_reasoning deliberately records it unverified; this is
                # the only place that can promote it, and without this call the store would never hold a
                # confirmed reasoning fact at all.
                models.confirm_reasoning(model, kw)
            else:
                raise
        text = m.choices[0].message.content or ""
        it, ot = m.usage.prompt_tokens, m.usage.completion_tokens
    return pricing.realtime_cost(model, it, ot, provider=prov), it, ot, text   # prov pins a bare multi-vendor id to the right price


def _variants(intent, base_model, models, instructions, efforts=None):
    """Default variant set if none specified: terse-output + (a cheaper model if we can name one).
    `efforts` adds the reasoning-effort axis: one arm per (model, tier), which is how a tier stops being a
    literal somebody typed and becomes a measured property of the work."""
    vs = []
    for m in (models or [base_model]):
        for eff in (efforts or []):
            vs.append(dict(label=f"effort:{m}:{eff}", model=m, instr="", effort=eff))
    if vs:
        return vs
    for ins in (instructions or []):
        vs.append(dict(label=f"instr:{ins[:18]}", model=base_model, instr="\n\n" + ins))
    for m in (models or []):
        vs.append(dict(label=f"model:{m}", model=m, instr=""))
    if not vs:
        vs.append(dict(label="terse-output", model=base_model, instr=_TERSE))
    return vs


def experiment(intent, models=None, instructions=None, n=20, run=False, reconsider=False, mode="auto"):
    """A/B/n-test cheaper (model, instruction, effort) VARIANTS for `intent` against its stored call_io samples, and
    record which hold quality — the programmatic experiment API.

    intent: the job-type label whose sample corpus is tested. models / instructions: the variant axes (lists; None = a
    default terse-output + cheaper-model set from _variants). n: samples per variant. mode: the equivalence tier
    ('auto' | 'embed' | 'rubric' | 'custom:<module.fn>'). reconsider=True also retests models previously marked
    ineffective.

    ESTIMATE-FIRST: run=False (the default) only estimates and prints — no workload spend (meta-capped effort/discovery
    probes only). run=True makes REAL metered calls under the META cage (caps.meta), grades each output via
    equivalence.grade, and KILLS a variant whose pilot fails the quality bar before the full sample (a losing arm is
    never paid in full). SIDE EFFECTS when run: metered spend, console progress, and the ineffective-model denylist is
    updated. Returns a summary of the per-variant results (cost / score / verdict). A per-call failure is COUNTED, never
    silently swallowed; a deliberate spend stop or cap refusal propagates."""
    from ... import models as M
    base_model = _base_model(intent)
    samples = _samples(intent, base_model, n) if base_model else []
    if not samples:
        print(f"experiment — no call_io samples for intent '{intent}'. Run `spendguard fetch-io` first.")
        return dict(ok=False)
    # soft denylist: skip models already known-ineffective for this intent (unless --reconsider)
    keep_models, skipped = [], []
    for m in (models or []):
        bad = M.ineffective(m, intent)
        if bad and not reconsider:
            skipped.append((m, bad))
        else:
            keep_models.append(m)
    for m, (reason, conf, ts) in skipped:
        print(f"  ⊘ skipping {m} — known ineffective for '{intent}' ({reason}; {(ts or '')[:10]}). "
              f"--reconsider to retest (it may have improved).")
    variants = _variants(intent, base_model, keep_models, instructions)

    # baseline cost from the stored samples (no spend)
    base_cost = 0.0
    for prompt, ref, _m in samples:
        base_cost += pricing.realtime_cost(base_model, _count_tokens(prompt, base_model), _count_tokens(ref, base_model))
    base_per = base_cost / len(samples)

    print(f"experiment — intent '{intent}'  baseline {base_model}  ({len(samples)} samples), "
          f"caged {META}:experiment")
    print(f"  baseline ~${base_per:.5f}/call (computed from stored I/O; no spend)")
    # estimate variant cost (in tok known; out ≈ reference length, terse ≈ half)
    est = 0.0
    for v in variants:
        for prompt, ref, _m in samples:
            it = _count_tokens(prompt + v["instr"], v["model"])
            ot = _count_tokens(ref, v["model"]) // (2 if "terse" in v["label"] else 1)
            est += pricing.realtime_cost(v["model"], it, ot)
    _m = _meta()   # None when the ledger can't be READ — formatting None with :.4f raises TypeError (not $0 spent)
    _spent = f"${_m:.4f}" if _m is not None else "unknown (ledger unread)"
    print(f"  {len(variants)} variant(s) × {len(samples)} samples  ESTIMATE: ~${est:.4f}  "
          f"(meta ${config.meta_cap():.0f}/day · spent {_spent})")
    if not run:
        print("  variants: " + ", ".join(v["label"] for v in variants))
        from ... import ui; ui.estimate_only(action="run the A/B experiment", cost=est)
        return dict(ok=True, est=est)

    # GRADUATED: pilot small → kill clear losers cheap → expand survivors → report match ± stderr.
    # Guards against the law of small numbers: you SEE the uncertainty, losers waste only the pilot, and
    # a survivor's calls are real output (not lost if you then keep them — see --keep idea in docs).
    pilot = min(KILL_PILOT, len(samples))
    print(f"\n  graduated: pilot {pilot}, then expand survivors to {len(samples)} "
          f"(kill if match < {int(KILL_THRESH*100)}% at pilot)\n")
    print(f"  {'variant':<22}{'$/call':>10}{'cost vs base':>13}{'match±stderr':>16}  verdict")
    print(f"  {'baseline(' + base_model[:12] + ')':<22}{('$%.5f' % base_per):>10}{'—':>13}{'—':>16}  reference")
    results = []

    def _measure(v, subset):
        costs, scores, tiers, struct, fails = [], [], [], [], []
        for prompt, ref, _m in subset:
            try:
                cost, _it, _ot, text = _call(v["model"], prompt + v["instr"])   # wire budget = canonical output_budget (in _call)
                sc, tier = equivalence.grade(ref, text, mode=mode, model=v["model"])
                st = equivalence.structural(ref, text)
                costs.append(cost); scores.append(sc); tiers.append(tier)
                if st is not None:
                    struct.append(st)
            except Exception as e:
                # COUNTED, NOT SWALLOWED. Every failure used to vanish here, and the caller reads
                # `killed = scores and mean(scores) < KILL_THRESH` — so a variant whose calls ALL failed
                # produced scores=[], which is falsy, which reads as NOT killed. The one variant proven
                # unable to answer was the one promoted from the pilot to the full sample, and paid for.
                fails.append(f"{type(e).__name__}: {str(e)[:80]}")
        return costs, scores, tiers, struct, fails

    with calls.context(intent=f"{META}:experiment"):
        for v in variants:
            costs, scores, tiers, struct, fails = _measure(v, samples[:pilot])
            # NO SCORES IS NOT A PASSING SCORE. `scores and mean < THRESH` evaluated to [] when every pilot
            # call failed, which is falsy, which meant "not killed" — so the variant that could not answer
            # at all was expanded to the full sample. A variant with no measurement is killed and SAID to
            # be killed for that reason, which is a different verdict from losing on quality.
            if not scores:
                print(f"  {v['label'][:21]:<22}{'—':>10}{'—':>13}{'no result':>16}  "
                      f"KILLED: {len(fails)}/{pilot} pilot call(s) failed"
                      + (f" ({fails[0]})" if fails else ""))
                results.append({"label": v["label"], "killed": True, "reason": "no successful pilot call",
                                "failures": len(fails), "sample_failures": fails[:3]})
                continue
            killed = (sum(scores) / len(scores)) < KILL_THRESH
            if not killed:                                  # expand survivors to the full sample
                c2, s2, t2, st2, f2 = _measure(v, samples[pilot:])
                fails += f2
                costs += c2; scores += s2; tiers += t2; struct += st2
            if not scores:
                print(f"  {v['label'][:21]:<22}{'ERR':>10}")
                continue
            n = len(scores)
            per = sum(costs) / n
            match = sum(scores) / n
            tier = max(set(tiers), key=tiers.count) if tiers else "?"
            fmt = (100 * sum(struct) / len(struct)) if struct else None
            var = sum((s - match) ** 2 for s in scores) / n
            stderr = (var ** 0.5) / (n ** 0.5)
            drop = (base_per - per) / base_per * 100 if base_per else 0
            if killed:
                verdict = f"✗ killed at pilot (N={n})"
            elif per >= base_per:
                verdict = "✗ not cheaper"
            elif match >= 0.97:
                verdict = "✅ adopt" + (" (N small)" if n < 10 else "")
            else:
                verdict = "⚠️ cheaper, output differs"
            fmt_s = f" · format {fmt:.0f}%" if fmt is not None else ""
            print(f"  {v['label'][:21]:<22}{('$%.5f' % per):>10}{('%+.0f%%' % -drop):>13}"
                  f"{('%.0f%% ±%.0f%% (N=%d)' % (100*match, 100*stderr, n)):>16}  {verdict}")
            print(f"      via {tier} equivalence{fmt_s}")
            results.append(dict(label=v["label"], per=per, drop=drop, match=match, stderr=stderr,
                                n=n, killed=killed, tier=tier, format=fmt))
            # self-learning denylist: a killed MODEL-swap is remembered as ineffective for this intent
            if killed and v["label"].startswith("model:"):
                M.mark_ineffective(v["model"], intent, f"{int(100*match)}% output-match at pilot (N={n})")
                print(f"      ↳ marked {v['model']} ineffective for '{intent}' — auto-skipped next time.")
    print("\n  adopt only variants that are cheaper AND keep output (match ≥ 97%). Wide ±stderr or small N "
          "= inconclusive — run more samples (`--n`) before trusting it. Losers were killed at the pilot to cap waste.")
    return dict(ok=True, results=results)


def _meta():
    """Meta spend today, or None if the ledger could not be READ. Returning 0.0 told the operator nothing had
    been spent when the truth was that nobody could tell — the same inversion as advisor._meta_spent."""
    from ... import budget, config
    try:
        return budget.meta_spent_today()
    except Exception as e:
        config.warn_once(f"[spendguard] meta spend today could not be read ({type(e).__name__}) — UNKNOWN.")
        return None


def _read_inputs(path):
    """Prompts from a chunk file: a batch .jsonl (OpenAI body.messages / Anthropic params.messages),
    {"prompt":...} per line, or a plain text file (one prompt per line). Returns [(custom_id, prompt)]."""
    items = []
    with open(path, errors="ignore") as _fh:            # closed deterministically
     for ln in _fh:
        ln = ln.strip()
        if not ln:
            continue
        try:
            o = json.loads(ln)
        except Exception:
            items.append((None, ln)); continue
        cid = o.get("custom_id")
        body = o.get("body") or o.get("params") or o
        prompt = None
        for m in (body.get("messages") or []):
            if (m.get("role") if isinstance(m, dict) else None) == "user":
                c = m.get("content"); prompt = c if isinstance(c, str) else json.dumps(c)
        prompt = prompt if prompt is not None else (o.get("prompt") or "")
        items.append((cid, prompt))
    return items


_BATCH_MAX = 25000        # requests per Batch-API job — the OpenAI hard cap (Anthropic's is higher, so this is safe for
#                           both). A promote larger than this is CHUNKED into ceil(N/_BATCH_MAX) batches, never truncated.


def _promote_batch(intent, model, instr, items, run):
    """Promote at SCALE via the Batch API (50% off, async), CHUNKED into <=_BATCH_MAX-request batches so EVERY request is
    submitted (never truncated/dropped). WORKLOAD spend (real intent). Returns {ok, provider, chunks, batches[, jsonls, est]}.

    The OpenAI path reuses the shared batch primitives (submit.build_chat_batch_jsonl + guarded_submit) rather than
    hand-writing the /v1/chat/completions envelope — so per-model params, the model OUTPUT BUDGET (not a hand-picked
    max_tokens), and a verifiably-accepted reasoning effort are applied the ONE canonical way. The Anthropic path keeps
    its own request build (the OpenAI Batch API serves only OpenAI ids). custom_id defaults to a GLOBAL 'i<index>' so ids
    stay unique across chunks; a per-chunk cap refusal from guarded_submit propagates (HALTS) after earlier chunks —
    which are real, kept production work — have already submitted."""
    from ... import adapters, models as M
    import tempfile, os
    prov = adapters.provider_for(model)
    chunks = [items[i:i + _BATCH_MAX] for i in range(0, len(items), _BATCH_MAX)]
    print(f"promote (BATCH) — winner {model} ({prov}) on {len(items):,} requests for '{intent}' in {len(chunks)} "
          f"batch(es) of <= {_BATCH_MAX:,}, KEEP output as production")
    if prov == "openai":
        # tasks = {custom_id, content} with the promote instruction folded into the prompt; the shared builder writes the
        # /v1/chat/completions envelope (per-model params + the model output budget + resolve_effort). reasoning=None
        # preserves promote's no-reasoning-effort behavior (and makes no discovery probe).
        from ...submit import build_chat_batch_jsonl, guarded_submit
        batches = []
        for ci, chunk in enumerate(chunks):
            fd, tasks_path = tempfile.mkstemp(suffix=".jsonl", prefix=f"promote_tasks_{intent.replace('/', '_')}_{ci}_")
            try:
                with os.fdopen(fd, "w") as f:
                    for idx, (cid, p) in enumerate(chunk):
                        f.write(json.dumps({"custom_id": cid or f"i{ci * _BATCH_MAX + idx}",
                                            "content": p + instr}) + "\n")
                req_path, _ = build_chat_batch_jsonl(tasks_path, model, reasoning=None)
            finally:
                try:
                    os.unlink(tasks_path)             # the built envelope (req_path) is the durable artefact, not the tasks temp
                except OSError:
                    pass
            with calls.context(intent=intent):        # WORKLOAD spend (real intent → your caps)
                bid = guarded_submit(req_path, model=model, cap_dollars=config.cap(), submit=run)
            batches.append({"jsonl": req_path, "batch": bid if run else None})
            print(f"  [batch {ci + 1}/{len(chunks)}] jsonl: {req_path}" + (f" — submitted {bid}" if run else ""))
        if run:
            print("  retrieve results with `spendguard fetch-io` or the batch output files when complete.")
        else:
            from ... import ui; ui.estimate_only(action=f"submit {len(chunks)} batch(es)", note="WORKLOAD caps apply")
        return dict(ok=True, provider=prov, chunks=len(chunks), batches=batches,
                    jsonls=[b["jsonl"] for b in batches], submitted=[b["batch"] for b in batches if b["batch"]])
    else:  # anthropic — gate estimates + caps on create; submit under workload context (OpenAI Batch API is OpenAI-only)
        from ... import gate
        batches, total_est = [], 0.0
        for ci, chunk in enumerate(chunks):
            reqs_body = [(cid or f"i{ci * _BATCH_MAX + idx}",
                          M.apply_call_params(model, {"model": model,
                                                      "max_tokens": adapters.output_budget(model, vendor=prov),
                                                      "messages": [{"role": "user", "content": p + instr}]}))
                         for idx, (cid, p) in enumerate(chunk)]
            reqs = [{"custom_id": cid, "params": body} for cid, body in reqs_body]
            if not run:
                est = gate._estimate_anthropic_requests(reqs)
                total_est += est["cost"]
                print(f"  [batch {ci + 1}/{len(chunks)}] ESTIMATE: {est['requests']:,} req · in~{est['in_tok']:,} "
                      f"out≤{est['out_tok']:,} -> ~${est['cost']:.2f} (batch).")
                continue
            import anthropic
            with calls.context(intent=intent):        # WORKLOAD; gate meters + caps on create
                b = anthropic.Anthropic(api_key=config.api_key("ANTHROPIC_API_KEY")).messages.batches.create(requests=reqs)
            batches.append({"batch": b.id})
            print(f"  [batch {ci + 1}/{len(chunks)}] submitted Anthropic batch {b.id}; retrieve results when complete.")
        if not run:
            from ... import ui
            ui.estimate_only(action=f"submit {len(chunks)} batch(es)", cost=total_est, note="WORKLOAD caps apply")
            return dict(ok=True, provider=prov, chunks=len(chunks), est=total_est)
        return dict(ok=True, provider=prov, chunks=len(chunks), batches=batches, submitted=[b["batch"] for b in batches])


def promote(intent, model, instruction="", input=None, out=None, n=None, run=False, batch=False):
    """Run a WINNING config on real inputs and KEEP the output — a successful test IS production work,
    not wasted spend. Runs under the REAL intent → WORKLOAD caps (not the meta cage). Estimate-first.
    --batch uses the Batch API (50% off, async) for true large chunks; else realtime for slices."""
    instr = ("\n\n" + instruction) if instruction else ""
    if input:
        items = _read_inputs(input)
    else:                                              # fall back to the slice we already have for the intent
        base = _base_model(intent)
        items = [(None, p) for p, _r, _m in _samples(intent, base, n or 50)]
    if n:
        items = items[:n]
    if not items:
        print(f"promote — no inputs (give --input <chunk.jsonl> or fetch-io samples for '{intent}').")
        return dict(ok=False)
    if batch:
        return _promote_batch(intent, model, instr, items, run)
    est = sum(pricing.realtime_cost(model, _count_tokens(p + instr, model), max(50, _count_tokens(p, model) // 2))
              for _c, p in items)
    print(f"promote — run winner {model} on {len(items)} inputs for '{intent}', KEEP output as production")
    print(f"  ⚠ this is WORKLOAD spend (real intent → your normal caps, NOT the meta cage). est ~${est:.4f}")
    if not run:
        from ... import ui; ui.estimate_only(action="produce + keep the output", cost=est, note="WORKLOAD spend")
        return dict(ok=True, est=est, items=len(items))
    out = out or f"promote_{intent.replace('/', '_')}.jsonl"
    kept, tot = 0, 0.0
    with calls.context(intent=intent):                 # REAL intent → workload caps (this is production)
        with open(out, "w") as f:
            for cid, p in items:
                try:
                    cost, _it, _ot, text = _call(model, p + instr)   # wire budget = canonical output_budget (in _call)
                    f.write(json.dumps({"custom_id": cid, "output": text}) + "\n")
                    kept += 1; tot += cost
                except Exception:
                    pass
    print(f"  kept {kept}/{len(items)} outputs → {out}  (${tot:.4f} — production work, not wasted).")
    print("  (for a full 25K-request chunk use the Batch API path; this realtime promote suits meaningful slices.)")
    return dict(ok=True, kept=kept, out=out, cost=tot)


def main(argv=None):
    """CLI entry for `spendguard experiment` — parse argv (None → sys.argv) and run experiment() in ESTIMATE-only mode
    unless --run is given (then real metered calls under caps.meta). Returns 0 on completion; argparse raises SystemExit
    on --help / a usage error, and an experiment() exception (config/pricing/provider/equivalence) propagates."""
    import argparse
    ap = argparse.ArgumentParser(prog="spendguard experiment")
    add_registered_cli_argument(ap, 'experiment/experiment.main/ap/--intent')
    add_registered_cli_argument(ap, 'experiment/experiment.main/ap/--model')
    add_registered_cli_argument(ap, 'experiment/experiment.main/ap/--instruction')
    add_registered_cli_argument(ap, 'experiment/experiment.main/ap/--n', type=int)
    add_registered_cli_argument(ap, 'experiment/experiment.main/ap/--reconsider')
    add_registered_cli_argument(ap, 'experiment/experiment.main/ap/--semantic')
    add_registered_cli_argument(ap, 'experiment/experiment.main/ap/--run')
    a = ap.parse_args(argv)
    experiment(a.intent, models=a.model, instructions=a.instruction, n=a.n, run=a.run,
               reconsider=a.reconsider, mode=a.semantic or "auto")
    return 0


def promote_main(argv=None):
    """CLI entry for `spendguard promote` — parse argv (None → sys.argv) and run promote() in ESTIMATE-only mode unless
    --run is given. --batch uses the Batch API (chunked into <=25K jobs), else realtime. Returns 0 on completion. Can
    trigger WORKLOAD spend / batch submission / output-file writes when --run; argparse raises SystemExit on --help /
    usage error, and a promote()/provider/file/config exception propagates."""
    import argparse
    ap = argparse.ArgumentParser(prog="spendguard promote")
    add_registered_cli_argument(ap, 'promote/experiment.promote_main/ap/--intent')
    add_registered_cli_argument(ap, 'promote/experiment.promote_main/ap/--model')
    add_registered_cli_argument(ap, 'promote/experiment.promote_main/ap/--instruction')
    add_registered_cli_argument(ap, 'promote/experiment.promote_main/ap/--input')
    add_registered_cli_argument(ap, 'promote/experiment.promote_main/ap/--out')
    add_registered_cli_argument(ap, 'promote/experiment.promote_main/ap/--n', type=int)
    add_registered_cli_argument(ap, 'promote/experiment.promote_main/ap/--batch')
    add_registered_cli_argument(ap, 'promote/experiment.promote_main/ap/--run')
    a = ap.parse_args(argv)
    promote(a.intent, a.model, instruction=a.instruction or "", input=a.input, out=a.out, n=a.n,
            run=a.run, batch=a.batch)
    return 0
