"""submit_gate.py — the ONE chokepoint every batch submission must pass.

Estimates the job's cost from the .jsonl (canonical pricing.py), REFUSES if it
exceeds the cap, logs the projection, then submits. New/edited scripts call
`guarded_submit(...)` instead of `client.batches.create(...)` directly — so no
job can be launched without its cost being checked first.

    from submit_gate import guarded_submit
    bid = guarded_submit("requests.jsonl", model="gpt-5.5", cap_dollars=50)

The gate's own estimate makes ZERO paid calls. Output tokens can't be known
before generation, so it uses each request's max_tokens as a CONSERVATIVE
ceiling (over-estimates → fails safe). Pass avg_out_tokens to override with a
measured value from your tiny test (see notes/COST_RUNBOOK.md).

CLI (estimate only, never submits):
    python scripts/submit_gate.py --jsonl requests.jsonl --model gpt-5.5 --cap 50
"""
import os, sys, json, argparse
import logging
import math
import time
import traceback

from ...pricing import normalize
from ... import pricing
from ... import bulk_resilience, config
from .execution_accessors import (
    _preflight_capped_body, _preflight_gate_options, _preflight_unknown_model_hint,
)

from ...config import HOME as _HOME, api_key as _api_key
SUBMISSION_AUDIT_DIRECTORY = "batch-gate-audits"
SUBMISSION_AUDIT_SUFFIX = ".gate.json"
AUDIT_DIR = str(_HOME / SUBMISSION_AUDIT_DIRECTORY)
CHAT_BATCH_REQUEST_FILENAME = "requests.jsonl"
CHAT_BATCH_REQUEST_DIRECTORY_PREFIX = "spendguard-batch-req-"
EMBEDDING_OUTPUT_BASIS = "embeddings(out=0)"
OPENAI_EMBEDDINGS_BATCH_ENDPOINT = "/v1/embeddings"
PREFLIGHT_OUTPUT_TOKEN_CAP = 16
_owned_chat_batch_directories = {}


class AcceptedBatchIdWithMissingCapRecord(str):
    """A string-compatible accepted batch ID whose cap record was not written."""

    cap_record_missing = True


def report_accepted_batch_calls_gap(batch_id, intent, error):
    """Spool a diagnostic, never a charge to replay: the money ledger already has it."""
    from spendguard.manage.admission import admission_accessors
    payload = {"capture_gap": True, "batch_calls_gap": True, "batch_id": batch_id,
               "intent": intent, "error": repr(error), "error_class": type(error).__name__,
               "error_text": str(error)}
    from spendguard.generate.spend_capture import spool_capture_gap_diagnostic
    retry_path = spool_capture_gap_diagnostic(payload, admission_accessors)
    try:
        marker = admission_accessors.resolve_describe_spend_event_retry_spool(retry_path)
        if retry_path is None:
            marker += "; DURABLE MARKER FAILED"
        print(f"[budget] CAPTURE GAP: calls row missing for batch {batch_id}, intent {intent!r}: "
              f"{error!r}; {marker}. The batch is not counted toward its cap.", file=sys.stderr)
    except Exception:
        pass


_tiktoken_warned = False


def _warn_if_no_tiktoken():
    """The INPUT token count feeds an AUTHORIZATION decision (the cap check). Without tiktoken it degrades to a
    char/4 heuristic that can mis-size that decision materially (measured: installing tiktoken changed a job's input
    count enough to flip the cap). Warn LOUDLY, once, so a heuristic is never a SILENT authorization input."""
    global _tiktoken_warned
    if _tiktoken_warned:
        return
    _tiktoken_warned = True
    try:
        import tiktoken  # noqa: F401
    except Exception:
        print("[submit_gate] tiktoken is NOT installed — the input token count feeding the cost/cap decision is a "
              "char/4 HEURISTIC, not a real BPE count, and can mis-size authorization. `pip install tiktoken` in the "
              "gated venv for an exact count before trusting a batch estimate.", file=sys.stderr)


def _count_tokens(text, model):
    """Provider-aware INPUT token estimate: a REAL BPE base (exact tiktoken encoding for OpenAI models) × the
    MEASURED per-provider o200k→native factor (provider_tokens). This is what makes an anthropic/gemini/glm
    estimate honest instead of an OpenAI-tokenizer proxy. Signature is unchanged (text, model) so every caller —
    bakeoff, effort_titration, experiment — improves at once. Fail-open all the way down (never raises)."""
    from ... import provider_tokens
    from . import execution_accessors
    _warn_if_no_tiktoken()                            # the input count authorizes spend — a char/4 proxy must be loud
    try:
        prov = execution_accessors.resolve_provider_for(model)
    except Exception:
        prov = None                                   # unknown id → provider_tokens uses the o200k proxy (still real BPE)
    return provider_tokens.count_text(text, provider=prov, model=model)


# How far a projection may exceed the caller's OWN stated expectation before this refuses. Not a judgement
# about the work — a tolerance band on two numbers, named here (it was an inline 1.2 with the "20%" spelled
# out in the message beside it, so changing one silently made the other a lie) and overridable per call.
DEFAULT_OVERRUN_TOLERANCE = 1.2


class UnsupportedBatchEndpoint(ValueError):
    """An endpoint cannot be safely priced by the batch estimator."""


def estimate_openai_batch_row(row, fallback_model=None, *, intent=None, declared_out=None, provider="openai",
                              allow_unknown_images=False):
    """Count one batch request identically for submission and upload admission."""
    from ... import content_tokens, expected_output
    from spendguard.store.reference_data import model_record
    body = row.get("body", {})
    model = body.get("model") or fallback_model
    if not model:
        raise ValueError("batch request missing model")
    endpoint = row.get("url")
    if endpoint is None and "messages" in body:
        endpoint = "/v1/chat/completions"
    if endpoint not in ("/v1/chat/completions", "/v1/responses", OPENAI_EMBEDDINGS_BATCH_ENDPOINT):
        raise UnsupportedBatchEndpoint(f"unsupported batch endpoint: {endpoint!r}")
    record = model_record(model) or {}
    kind = (record.get("capabilities") or {}).get("mode")
    # Rerank has no supported batch endpoint; embedding models require their own endpoint.
    if kind == "rerank" or (kind and (kind == "embedding") != (endpoint == OPENAI_EMBEDDINGS_BATCH_ENDPOINT)):
        raise ValueError(f"{kind} model {model!r} cannot use batch endpoint {endpoint!r}")
    count = lambda text: _count_tokens(text, model)  # noqa: E731
    if endpoint == OPENAI_EMBEDDINGS_BATCH_ENDPOINT:
        value = body.get("input")
        items = value if isinstance(value, list) else [value]
        if items and all(isinstance(item, int) for item in items):
            sizes = [len(items)]
        else:
            sizes = [count(item) if isinstance(item, str) else len(item) if isinstance(item, (list, tuple)) else 1 if isinstance(item, int) else 0 for item in items]
        return dict(model=model, in_tok=sum(sizes), out_tok=0, ceiling_out=0,
                    request_max=max(sizes, default=0), out_basis=EMBEDDING_OUTPUT_BASIS, media_units=0)
    contents = [m.get("content", "") for m in body.get("messages", [])]
    if endpoint == "/v1/responses":
        if body.get("instructions"):
            contents.append(body["instructions"])
        value = body.get("input")
        if isinstance(value, str):
            contents.append(value)
        elif isinstance(value, list):
            contents.extend(item.get("content", item if item.get("type") == "input_image" else item.get("text", item))
                            if isinstance(item, dict) else str(item) for item in value)
    in_tok = media_units = 0
    for content in contents:
        tokens, details = content_tokens.count_detail(content, provider=provider, model=model, text_tokens=count,
                                                     allow_unknown_images=allow_unknown_images)
        in_tok += tokens
        media_units += details["images"] + details["pdf_pages"]
    ceiling = body.get("max_tokens") or body.get("max_completion_tokens") or body.get("max_output_tokens") or 0
    out, basis = expected_output.batch_output_estimate(model, intent=intent, declared_out=declared_out, ceiling=ceiling)
    return dict(model=model, in_tok=in_tok, out_tok=out, ceiling_out=int(ceiling), request_max=in_tok,
                out_basis=basis, media_units=media_units)


def _price_submission_model_totals(by_model, provider, batch):
    """Price each model's own token total before combining the job estimate.

    Both submission modes use the common current-card bound when a rate is missing.
    Retain that basis per model and at the job level so the cap and audit agree.
    """
    rows, bases = [], []
    for model, slot in by_model.items():
        amount, basis = pricing.estimated_model_token_cost(model, provider, slot["in"], slot["out"], batch=batch)
        row = {"model": normalize(model), "requests": slot["n"], "in_tok": slot["in"], "cost": amount,
               "price_basis": basis or "published rate"}
        rows.append(row)
        bases.append(basis or "published rate")
    return rows, bases


def estimate_submission_jsonl_cost(jsonl_path, model, batch=True, avg_out_tokens=None, provider="openai", intent=None):
    """Project cost of a /v1/chat/completions batch .jsonl. No paid calls.

    Image blocks are counted by their PIXELS via content_tokens, not by the length of their base64 — measuring
    the payload over-stated real vision batches ~25× and refused every one of them at the cap.

    OUTPUT is estimated by the measured/declared/ceiling basis (expected_output.batch_output_estimate, keyed by
    `intent`), NOT the send ceiling — the ceiling over-stated ~100x and made the cap unusable. A caller's measured
    `avg_out_tokens` declares expected output per request, like Anthropic's `expected_out_tokens`.

    Every model is counted and priced separately before totals are combined. Missing
    published rates use the shared current same-kind bound, including batch jobs.
    The per-model rows retain each price basis; the job also exposes an estimated
    basis when any row uses one. The cap consumes the same summed amount as the
    audit record, so an estimated rate cannot escape admission or appear as free.
    """
    in_tok = 0
    out_est = 0        # Σ per-request EXPECTED output (measured/declared/ceiling basis) — the realistic estimate, NOT the ceiling
    img = 0
    out_basis = "unknown"      # bound BEFORE the loop: an empty/blank-only .jsonl left it undefined and the
                               # return line raised UnboundLocalError — a crash instead of "0 requests"
    # PER-MODEL TOKENS. Tokens were already counted against each request's OWN model (`body.get("model")`),
    # then the whole total was priced at the one `model` argument. A .jsonl mixing a cheap and an expensive
    # model — the normal shape when you fan one job across tiers — was therefore costed entirely at whichever
    # rate the caller passed, in either direction. Accumulate per model and sum the per-model costs.
    by_model = {}
    declared = avg_out_tokens if avg_out_tokens is not None and avg_out_tokens > 0 else None
    used_heuristic = False
    try:
        import tiktoken  # noqa
    except Exception:
        used_heuristic = True
    # errors="replace", not "ignore": this is a COST estimate — silently DROPPING invalid bytes undercounts the
    # tokens (and the $), whereas replace keeps a placeholder per bad byte so the count can't shrink below reality.
    from spendguard.platform import iter_jsonl_records
    with open(jsonl_path, errors="replace") as fh:     # (also: was an unclosed open() — one leaked fd per estimate)
      for line in iter_jsonl_records(fh):
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        measured = estimate_openai_batch_row(row, model, intent=intent, declared_out=declared, provider=provider)
        row_model = measured["model"]
        slot = by_model.setdefault(row_model, {"in": 0, "out": 0, "n": 0})
        slot["n"] += 1
        slot["in"] += measured["in_tok"]
        slot["out"] += measured["out_tok"]
        in_tok += measured["in_tok"]
        out_est += measured["out_tok"]
        img += measured["media_units"]
        out_basis = measured["out_basis"]
    out_tok = out_est
    model_costs, price_bases = _price_submission_model_totals(by_model, provider, batch)
    cost = sum(row["cost"] for row in model_costs)
    models_seen = sorted(by_model)
    result = dict(requests=sum(slot["n"] for slot in by_model.values()),
                in_tok=in_tok, out_tok=out_tok, cost=cost, media=bool(img), media_units=img,
                out_basis=out_basis,
                token_basis=("char/4 heuristic — install tiktoken for accuracy" if used_heuristic else "tiktoken"),
                model=(normalize(models_seen[0]) if len(models_seen) == 1 else normalize(model)),
                # NAME THE MIXTURE. A single `model` field on a multi-model file reads as "this is what you
                # are buying" and hid the fact that the total spans rates; the per-model split is the receipt.
                models=sorted(model_costs, key=lambda row: row["model"]),
                mode=("batch" if batch else "realtime"))
    if any(basis != "published rate" for basis in price_bases):
        result["price_basis"] = price_bases[0] if len(set(price_bases)) == 1 else price_bases
    return result


def build_chat_batch_jsonl(tasks_path, model, system=None, max_out=None, reasoning="minimal",
                           schema=None, schema_name="result"):
    """Build an OpenAI /v1/chat/completions Batch-API request .jsonl FROM TASKS, so a caller supplies only
    {custom_id, content} lines + one shared `system` + a `model` and NEVER hand-rolls the per-model request
    envelope. spendguard builds each line's `body` through models.apply_call_params — the ONE authority for
    tokens_param (max_tokens vs max_completion_tokens) — so a caller can never send a model-wrong param again (the
    failure that returned 250/250 HTTP 400 "'max_tokens' is not supported ... use 'max_completion_tokens'"). Batch
    and realtime therefore cannot drift: both build through the same models.py path.

    `custom_id` is preserved VERBATIM — it is the caller's mapping key and comes back on each result line; spendguard
    never invents an index/hash the caller can't reconstruct. `system` is sent as a system message (once per request).

    STRUCTURED OUTPUT RIDES THE SAME BINDING AS REALTIME. `schema` (a JSON Schema) makes every line carry the vendor's
    strict `response_format` through adapters.json_schema_request — the one function the realtime path also uses —
    so a batch can never be built with a hand-rolled strict adaptation that disagrees with the realtime one. That
    function puts an inexpressible schema in the prompt for local validation. A batch therefore avoids sending
    a response_format the vendor would reject on every row.

    A TASK MAY OVERRIDE THE SHARED DEFAULTS. A pool that coalesces several activities into one submission (the
    DataLoader pattern: same model, different prompts) has requests with different system messages and different
    shapes, and OpenAI requires one MODEL per batch, not one prompt. So a task line may carry its own `system`,
    `schema` and `schema_name`; absent keys fall back to the shared arguments. The contract stays one line = one
    request = one custom_id.

    REASONING is resolved by models.resolve_effort(model, reasoning), NOT the raw family value — because a batch
    CANNOT heal per row the way adapters.call does, so the reasoning_effort must be VERIFIABLY accepted up front.
    resolve_effort discovers + records the accepted set (gpt-5.6-luna REJECTS the family default 'minimal' → a 400
    the batch cannot recover from) and returns the accepted value, or None to OMIT the param. The output ceiling
    floors to adapters.TOKEN_FLOOR when the caller names no `max_out` — the SAME "nobody named a number → start high"
    floor the realtime path applies to EVERY model — so reasoning can't empty the reply (the max_output_poisoning
    trap). A cap is billed by ACTUAL tokens, so over-provisioning is harmless. `max_out` / `reasoning` override.

    Writes to a FRESH temp .jsonl (never a caller-supplied path — so the task input can never be clobbered) and
    returns (built_path, n_tasks); the caller submits/inspects that path and passes it to
    ``release_chat_batch_jsonl`` when done. Refuses a
    non-OpenAI model (the OpenAI Batch API serves only OpenAI ids) and a task line missing custom_id/content —
    fail-closed, never a silent drop; a partial temp is unlinked on any error."""
    import json, os, tempfile
    from ... import models
    from . import execution_accessors
    prov = execution_accessors.resolve_provider_for(model)
    if prov != "openai":
        raise ValueError(f"build_chat_batch_jsonl: the OpenAI /v1/chat/completions Batch API serves only OpenAI "
                         f"models; got {model!r} (provider {prov!r}). Use the lane fan / a provider batch instead.")
    # spendguard OWNS the output budget (adapters.output_budget; docs/CANONICAL_CONCERNS.json) — the caller's `max_out`
    # is IGNORED, the budget is the model CEILING. A batch can't heal per row, so starting at the ceiling is exactly
    # right: max_output is billed on ACTUAL tokens, so the max is free and no reasoning reply or structured JSON can
    # silently truncate. Batch and realtime share the ONE home, so they cannot drift on the send budget.
    if max_out:
        execution_accessors.resolve__warn_once_caller_maxtokens("batch:" + str(model), int(max_out))   # caller max_out ignored — warned once
    out_cap = execution_accessors.resolve_output_budget(model)
    _eff = models.resolve_effort(model, reasoning)   # the VERIFIABLY-ACCEPTED reasoning_effort — a batch can't heal
    #   per row, so this resolves up front (discovers + records the accepted set); a family default the endpoint
    #   rejects (gpt-5.6-luna: 'minimal') never reaches a batch. None → OMIT the param (model default).
    output_owner = tempfile.TemporaryDirectory(prefix=CHAT_BATCH_REQUEST_DIRECTORY_PREFIX)
    out_path = os.path.join(output_owner.name, CHAT_BATCH_REQUEST_FILENAME)
    n = 0
    try:
        with open(out_path, "x") as fout, open(tasks_path, errors="replace") as fin:   # READ input, WRITE a fresh temp
            for ln in fin:
                s = ln.strip()
                if not s:
                    continue
                try:
                    task = json.loads(s)
                except Exception as e:
                    raise ValueError(f"batch task line is not JSON ({str(e)[:80]}) — each line must be "
                                     f'{{"custom_id": <id>, "content": <text>}}') from e
                cid = task.get("custom_id") if isinstance(task, dict) else None
                content = task.get("content") if isinstance(task, dict) else None
                if cid is None or content is None:
                    raise ValueError('each batch task line must be a JSON object with "custom_id" (your mapping key, '
                                     'preserved verbatim) and "content" (the user text)')
                t_system = task.get("system", system)             # per-task overrides; absent → the shared default
                t_schema = task.get("schema", schema)
                t_name = task.get("schema_name", schema_name)
                msgs = ([{"role": "system", "content": t_system}] if t_system else []) + \
                       [{"role": "user", "content": content}]
                raw_model = model.split(":", 1)[1] if ":" in model else model   # vendor API takes the BARE id; the full
                #   'openai:…' id 404s — the SAME strip every realtime path does. apply_call_params gets the FULL id.
                body = {"model": raw_model, "max_tokens": out_cap, "messages": msgs}
                models.apply_call_params(model, body, dialect="openai")   # tokens_param (max_tokens vs max_completion_tokens)
                if _eff is None:
                    body.pop("reasoning_effort", None)   # endpoint takes no accepted effort → OMIT (model default)
                else:
                    body["reasoning_effort"] = _eff      # the resolve_effort accepted value (overrides the family guess)
                from .schema import unserved_endpoint_reason
                unsupported_endpoint = unserved_endpoint_reason(raw_model)
                if unsupported_endpoint:
                    raise ValueError(unsupported_endpoint)
                if t_schema is not None:
                    selection = execution_accessors.resolve_json_schema_request(
                        "openai", t_schema, name=t_name, model=raw_model, route="batch_chat")
                    schema_prompt = selection.pop("_schema_prompt", None)
                    if schema_prompt:
                        if body["messages"] and body["messages"][0]["role"] == "system":
                            body["messages"][0]["content"] += "\n\n" + schema_prompt
                        else:
                            body["messages"].insert(0, {"role": "system", "content": schema_prompt})
                    body.update(selection)
                fout.write(json.dumps({"custom_id": cid, "method": "POST", "url": "/v1/chat/completions",
                                       "body": body}) + "\n")
                n += 1
        if not n:
            raise ValueError(f"no tasks in {tasks_path} (each line = a JSON object {{custom_id, content}})")
    except Exception:
        output_owner.cleanup()      # never leave a partial/empty temp envelope behind
        raise
    _owned_chat_batch_directories[out_path] = output_owner
    return out_path, n


def release_chat_batch_jsonl(built_path):
    """Release an exact temporary batch path minted by ``build_chat_batch_jsonl``."""
    output_owner = _owned_chat_batch_directories.pop(built_path, None)
    if output_owner is None:
        raise ValueError(f"not an owned chat batch path: {built_path!r}")
    output_owner.cleanup()


class BatchAdmissionDeadlineRefused(RuntimeError):
    """A declared native-batch admission deadline is invalid or exhausted."""


_BATCH_ADMISSION_RETRIES = 0
_batch_admission_logger = logging.getLogger(__name__)


def _batch_admission_options(deadline_at, stage):
    """Recompute control-plane timeout from the SAME absolute monotonic deadline."""
    if deadline_at is None:
        return {}
    if isinstance(deadline_at, bool) or not isinstance(deadline_at, (int, float)) or not math.isfinite(deadline_at):
        raise BatchAdmissionDeadlineRefused(
            f"REFUSED: {stage}: deadline_at must be a finite monotonic timestamp; got {deadline_at!r}")
    remaining = deadline_at - time.monotonic()
    if remaining <= 0:
        raise BatchAdmissionDeadlineRefused(
            f"REFUSED: {stage}: batch admission deadline {deadline_at!r} exhausted (remaining={remaining!r})")
    return {"timeout": remaining}


def _preflight_first_request(provider, first_request, endpoint, *, deadline_at=None):
    """Check the first request before booking or submitting a batch.

    Output is capped tiny for this liveness check. Anthropic streams until the
    first provider event proves acceptance, then closes the stream.
    The SDK create method remains gated: its ordinary realtime estimate and budget
    admission happen before the request, and its stream proxy records observed usage
    on exit. Disable only the gate's optional output autotuning for this probe.

    OpenAI chat still probes with its existing small output cap; embeddings use the
    first input as built. An admission deadline, when supplied, bounds the OpenAI
    request and changes errors into BatchAdmissionDeadlineRefused exceptions.

    A suggestion is appropriate only when an HTTP response identifies the requested
    model as unknown. SDK-side failures do not constitute a provider verdict, and a
    suggestion identical to the requested model would not help the caller.
    Otherwise return a failure so the batch door refuses rather than guessing.
    """
    try:
        req = first_request or {}
        body = dict(req.get("body") or req.get("params") or {})   # OpenAI jsonl line = 'body'; Anthropic request = 'params'
        if not body:
            return {"ok": True}                              # the builders guarantee >=1 line; nothing to probe → don't block
        raw = body.get("model") or ""
        if provider == "openai":
            from openai import OpenAI
            client = OpenAI(api_key=_api_key("OPENAI_API_KEY"))
            if deadline_at is not None:
                client = client.with_options(max_retries=_BATCH_ADMISSION_RETRIES)
            if endpoint == OPENAI_EMBEDDINGS_BATCH_ENDPOINT:
                client.embeddings.create(**body, **_batch_admission_options(deadline_at, "preflight"))             # one input → cheap; exercises model id / auth / dimensions
            else:
                from spendguard.store.reference_data import models
                probe = _preflight_capped_body(body, ("max_completion_tokens", "max_tokens"), PREFLIGHT_OUTPUT_TOKEN_CAP,
                                               models.tokens_param(raw, dialect="openai"))
                create = client.chat.completions.create
                create(**probe, **_preflight_gate_options(create, config), **_batch_admission_options(deadline_at, "preflight"))
        elif provider == "anthropic":
            import anthropic
            client = anthropic.Anthropic(api_key=_api_key("ANTHROPIC_API_KEY"))
            create = client.messages.create
            from spendguard.store.reference_data import models
            probe = _preflight_capped_body(body, ("max_tokens",), PREFLIGHT_OUTPUT_TOKEN_CAP,
                                           models.tokens_param(raw, dialect="anthropic"))
            with create(**probe, stream=True, **_preflight_gate_options(create, config)) as stream:
                next(iter(stream))
        else:
            return {"ok": True}                              # unknown door — do not block (never reached for the two doors)
        return {"ok": True}
    except BatchAdmissionDeadlineRefused:
        raise
    except Exception as e:
        from .vendor_call import is_model_not_found_result
        if is_model_not_found_result(e):
            return {"ok": False, "error": str(e), "provider_error": getattr(e, "body", None) or str(e), "hint": ""}
        if deadline_at is not None:
            _batch_admission_logger.exception("Batch admission preflight failed")
            raise BatchAdmissionDeadlineRefused(
                f"REFUSED: batch admission preflight failed: {e!r}\n{traceback.format_exc()}") from e
        hint = ""
        try:
            hint = _preflight_unknown_model_hint(e, provider, raw)
        except Exception:
            pass
        return {"ok": False, "error": str(e), "hint": hint, "provider_error": getattr(e, "body", None)}


class BatchIdWithSubstitutions(str):
    """A batch id carrying the model substitutions applied before admission."""

    def __new__(cls, batch_id, notices):
        result = super().__new__(cls, batch_id)
        result.substitution_notices = notices
        if len(notices) == 1:
            result.substitution_notice = notices[0]
        result.cap_record_missing = getattr(batch_id, "cap_record_missing", False)
        return result


def resolve_batch_successor(model, *, rejected=None):
    """Apply the realtime successor contract to a model on the batch lane."""
    from . import vendor_call
    decision = {}
    successor = vendor_call.resolve_request_successor(
        "openai", model, decision, lane=vendor_call.BATCH_UNSERVED_LANE, rejected=rejected)
    notice = decision.get("substitution_notice")
    if decision.get("error"):
        error = RuntimeError(decision["error"])
        error.substitution_notices = [notice] if notice else []
        raise error
    return successor, notice


def guarded_submit(jsonl_path, model, cap_dollars, batch=True, avg_out_tokens=None,
                   expected_cost=None, submit=True, request_cap=25000,
                   overrun_tolerance=DEFAULT_OVERRUN_TOLERANCE, endpoint="/v1/chat/completions", intent=None,
                   metadata=None, preflight=True, force=False, *, deadline_at: float | None = None,
                   _rejected_request=None, substitution_notices=()):
    """Resolve every prebuilt request before estimating, gating, and submitting it.

    Wrapper doors may already have resolved a requested name. Their notices join
    those discovered in JSONL here; absent notices are discarded at this boundary.
    The durable batch audit owns the combined facts, so collection after a restart
    reports the original request as well as the model actually submitted.
    """
    import tempfile
    from spendguard.store.call_corpus import call_corpus_accessors

    jsonl_path = os.fspath(jsonl_path)
    resolutions = {}
    def batch_resolution(requested):
        if requested not in resolutions:
            rejection = (_rejected_request[1] if _rejected_request and _rejected_request[0] == requested else None)
            resolutions[requested] = (resolve_batch_successor(requested, rejected=rejection) if rejection else
                                      resolve_batch_successor(requested))
        return resolutions[requested]

    with tempfile.TemporaryDirectory(prefix=CHAT_BATCH_REQUEST_DIRECTORY_PREFIX) as directory:
        resolved_path = os.path.join(directory, CHAT_BATCH_REQUEST_FILENAME)
        changed = False
        with open(jsonl_path, encoding="utf-8") as source, open(resolved_path, "w", encoding="utf-8") as target:
            for line in source:
                if not line.strip():
                    target.write(line)
                    continue
                row = json.loads(line)
                body = row.get("body") or {}
                requested = body.get("model") or model
                successor, notice = batch_resolution(requested)
                if notice:
                    row["body"] = {**body, "model": successor}
                    changed = True
                target.write(json.dumps(row) + "\n")
        resolved_model, _ = resolutions.get(model, (model, None))
        notices = list(filter(None, substitution_notices))
        for _, notice in resolutions.values():
            if notice and notice not in notices:
                notices.append(notice)
        previous = dict(call_corpus_accessors.resolve_calls_current())
        if notices:
            snapshot = dict(previous.get("routing_snapshot") or {})
            snapshot["substitution_notices"] = notices
            if len(notices) == 1:
                snapshot["substitution_notice"] = notices[0]
            call_corpus_accessors.resolve_calls_set_context(routing_snapshot=snapshot)
        try:
            result = _submit_resolved_batch_jsonl(
                resolved_path if changed else jsonl_path, resolved_model, cap_dollars, batch=batch,
                avg_out_tokens=avg_out_tokens, expected_cost=expected_cost, submit=submit,
                request_cap=request_cap, overrun_tolerance=overrun_tolerance, endpoint=endpoint,
                intent=intent, metadata=metadata, preflight=preflight, force=force, deadline_at=deadline_at,
                audit_jsonl_path=jsonl_path, substitution_notices=notices)
            return BatchIdWithSubstitutions(result, notices) if result is not None and notices else result
        except Exception as error:
            from .vendor_call import is_model_not_found_result
            if (_rejected_request is None and not notices and is_model_not_found_result(
                    getattr(error, "preflight_result", None))):
                return guarded_submit(jsonl_path, model, cap_dollars, batch=batch, avg_out_tokens=avg_out_tokens,
                    expected_cost=expected_cost, submit=submit, request_cap=request_cap,
                    overrun_tolerance=overrun_tolerance, endpoint=endpoint, intent=intent, metadata=metadata,
                    preflight=preflight, force=force, deadline_at=deadline_at,
                    _rejected_request=(error.rejected_model, error.preflight_result))
            error.substitution_notices = notices
            raise
        finally:
            call_corpus_accessors._local.ctx = previous


def _submit_resolved_batch_jsonl(jsonl_path, model, cap_dollars, batch=True, avg_out_tokens=None,
                   expected_cost=None, submit=True, request_cap=25000,
                   overrun_tolerance=DEFAULT_OVERRUN_TOLERANCE, endpoint="/v1/chat/completions", intent=None,
                   metadata=None, preflight=True, force=False, *, deadline_at: float | None = None,
                   audit_jsonl_path=None, substitution_notices=()):
    """Estimate -> enforce cap -> PRE-FLIGHT one live request -> log -> submit. Raises RuntimeError if it won't pass. `endpoint` is the Batch API
    target the .jsonl lines address ('/v1/chat/completions' by default, '/v1/embeddings' for an embeddings batch) —
    it must match the lines' `url`, so it is a parameter, not a hardcoded literal at the batches.create call.

    `intent` is the caller's job-type label. It is set on the recording CONTEXT for the duration of the submit so the
    gate's provisional batch-cost row (gate._decide_and_account → calls.record_call, fired synchronously inside the
    gated files.create) attributes to it instead of '(none)' — a batch is attributable work, and its spend must carry
    its intent from submission, not only when reconcile later matches it by batch_id.

    `metadata` (an OpenAI batch metadata dict, keys/values ≤64/512 chars, ≤16 pairs) is attached to the created batch.
    batch_tracker.submit_offload uses it to stamp a DETERMINISTIC offload key on the batch so a crashed-then-retried
    offload is de-duplicated against the provider's own batch list (exactly-once) instead of double-submitting.

    `deadline_at` is an optional finite absolute time.monotonic() timestamp for ADMISSION:
    preflight, upload and create each receive the remaining control-plane timeout with SDK retries
    disabled. None preserves existing behavior. It does not bound server-side batch completion
    (the provider completion_window does); execution deadlines require governed realtime."""
    # Native Batch returns an asynchronous ID: completion_window="24h" governs server execution.
    # deadline_at is ADMISSION ONLY (absolute time.monotonic coordinates, like StormRequestContract).
    # None preserves the existing unbounded admission behavior. SDK timeouts bound control-plane
    # requests only, never server-side completion. Work requiring an execution deadline must use
    # storm_submit's governed realtime path; native Batch has no execution-deadline channel.
    _batch_admission_options(deadline_at, "admission")
    try:
        est = estimate_submission_jsonl_cost(jsonl_path, model, batch=batch, avg_out_tokens=avg_out_tokens, intent=intent)
    except Exception as error:
        from spendguard.manage.admission import admission_accessors
        admission_accessors.resolve__log({"decision": "estimate_unavailable_refused", "model": model,
                                          "cause": f"{type(error).__name__}: {error}"})
        raise
    from spendguard.store.call_corpus import call_corpus_accessors as _estimate_context
    estimate_result = _estimate_context.resolve_calls_current().get("batch_estimate_result")
    if estimate_result is not None:
        estimate_result.update(est)
    if submit:
        bulk_resilience.require_resilient(est["requests"], chunked=False, checkpointed=False,
                                          force=force, where="guarded_submit",
                                          min_units=config._cfg_get("bulk", "resilience_min_units", None))
    print(f"[submit_gate] {est['requests']:,} req · {est['mode']} · in={est['in_tok']:,} "
          f"out={est['out_tok']:,} ({est['out_basis']}; {est['token_basis']}) -> ${est['cost']:,.2f}")

    if est["requests"] > request_cap:
        raise RuntimeError(f"REFUSED: {est['requests']:,} requests > request_cap {request_cap:,} "
                           f"(chunk it; OpenAI batch limit + blast-radius control).")
    if cap_dollars is not None and est["cost"] > cap_dollars:
        _b = est.get("out_basis", "?")
        if _b == "ceiling":                               # name the REAL cause: the estimate is a worst-case, not a projection
            _fix = ("the output estimate is on basis 'ceiling' — a WORST-CASE send limit, NOT a projection (it can "
                    "over-state ~shard_size× when a measured per-request stat was contaminated by a per-shard total). "
                    "Supply a measured avg_out_tokens, or seed one real run to learn the per-request size, then re-estimate")
        else:
            _fix = "pack more items/request, shrink the prompt, pick a cheaper model, or raise the cap deliberately"
        raise RuntimeError(f"REFUSED: projected ${est['cost']:,.2f} > cap ${cap_dollars:,.2f} "
                           f"(output basis '{_b}'; price basis {est.get('price_basis', 'published rate')}). {_fix}.")
    if expected_cost is not None and est["cost"] > expected_cost * overrun_tolerance:
        raise RuntimeError(f"REFUSED: projected ${est['cost']:,.2f} is "
                           f">{(overrun_tolerance - 1) * 100:.0f}% over your expected "
                           f"${expected_cost:,.2f} — re-check token assumptions before submitting.")

    os.makedirs(AUDIT_DIR, exist_ok=True)
    audit_jsonl_path = audit_jsonl_path or jsonl_path
    rec = dict(est); rec["jsonl"] = audit_jsonl_path; rec["cap"] = cap_dollars; rec["expected"] = expected_cost
    if substitution_notices:
        rec["substitution_notices"] = substitution_notices
    # DISAMBIGUATE by full path: keyed on basename alone, two jobs using same-named .jsonl files in DIFFERENT
    # directories mapped to one audit file and silently overwrote each other's trail. Append a short hash of the
    # absolute path (parsing, not a decision) so each source file keeps its own gate record.
    import hashlib as _hashlib
    import uuid as _uuid
    _tag = _hashlib.sha256(os.path.abspath(audit_jsonl_path).encode()).hexdigest()[:8]
    audit_path = os.path.join(AUDIT_DIR, f"{os.path.basename(audit_jsonl_path)}.{_tag}.{_uuid.uuid4().hex}{SUBMISSION_AUDIT_SUFFIX}")
    from spendguard.platform import publish_indexed_submission_audit
    audit_segment = publish_indexed_submission_audit(audit_path, rec)

    if not submit:
        print(f"[submit_gate] PASS (estimate only, submit=False). audit: {audit_segment}")
        return None

    # MANDATORY PRE-FLIGHT — a gate whose purpose is preventing wasted spend must not submit N requests that cannot
    # succeed. Send the FIRST built request live and require a 2xx BEFORE client.batches.create AND BEFORE booking the
    # estimate (record_accepted_batch_estimate below), so a model-wrong param / rejected reasoning_effort / unservable
    # response_format / auth failure / stale id surfaces as ONE error — not N — and never settles as phantom spend.
    # preflight=False bypasses deliberately (a caller who already pre-flighted).
    if preflight:
        import json as _jpf
        _first = None
        try:
            with open(jsonl_path, errors="replace") as _pfh:
                for _ln in _pfh:
                    if _ln.strip():
                        _first = _jpf.loads(_ln)
                        break
        except Exception as exc:
            if deadline_at is not None:
                _batch_admission_logger.exception("Batch admission preflight input failed")
                raise BatchAdmissionDeadlineRefused(
                    f"REFUSED: preflight input failed: {exc!r}\n{traceback.format_exc()}") from exc
            _first = None
        if _first is not None:
            _batch_admission_options(deadline_at, "preflight")
            _pf = _preflight_first_request("openai", _first, endpoint, **(
                {"deadline_at": deadline_at} if deadline_at is not None else {}))
            if not _pf["ok"]:
                error = RuntimeError(
                    f"PRE-FLIGHT FAILED — NOT submitting {est['requests']:,} requests and NOT booking the estimate. "
                    f"First request rejected by {endpoint}: {_pf['error']}{_pf.get('hint', '')}  "
                    f"(set preflight=False to bypass deliberately).")
                error.preflight_result = _pf
                error.rejected_model = (_first.get("body") or {}).get("model") or model
                raise error

    # passed the gate — submit via OpenAI, with the intent on the recording context so the gate's provisional batch
    # row (recorded synchronously inside the gated files.create) attributes to it, not '(none)'. Save + restore the
    # caller's exact context so the intent set here never leaks into a later call on this thread.
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    _prev_ctx = dict(_call_corpus_accessors.resolve_calls_current())
    _call_corpus_accessors.resolve_calls_current().pop("batch_expected_out", None)
    cap_record_errors = []
    _call_corpus_accessors.resolve_calls_set_context(intent=intent, batch_expected_out=(
        avg_out_tokens if avg_out_tokens is not None and avg_out_tokens > 0 else None))
    _call_corpus_accessors.resolve_calls_current()["batch_calls_failure"] = cap_record_errors.append
    _call_corpus_accessors.resolve_calls_current()["batch_force"] = bool(force)
    try:
        from openai import OpenAI
        client = OpenAI(api_key=_api_key("OPENAI_API_KEY"))
        if deadline_at is not None:
            client = client.with_options(max_retries=_BATCH_ADMISSION_RETRIES)
        with open(jsonl_path, "rb") as fh:        # the upload handle was never closed
            f = client.files.create(file=fh, purpose="batch",
                                    **_batch_admission_options(deadline_at, "upload"))
        # metadata carries batch_tracker's deterministic offload key so a crash-retried offload adopts THIS batch
        # (found by that key in the provider's batch list) instead of creating a duplicate — the exactly-once tag.
        _extra = {"metadata": metadata} if metadata else {}
        b = client.batches.create(input_file_id=f.id, endpoint=endpoint, completion_window="24h", **_extra,
                                  **_batch_admission_options(deadline_at, "create"))
        rec["batch_id"] = b.id
        try:
            publish_indexed_submission_audit(audit_path, rec)
        except (OSError, ValueError) as error:
            raise RuntimeError(f"Batch {b.id} was accepted but its audit update failed: {error}") from error
        for error in cap_record_errors:
            report_accepted_batch_calls_gap(b.id, _call_corpus_accessors.resolve_calls_current().get("intent"), error)
    except BatchAdmissionDeadlineRefused:
        raise
    except Exception as exc:
        if deadline_at is not None:
            _batch_admission_logger.exception("Batch admission dispatch failed")
            raise BatchAdmissionDeadlineRefused(
                f"REFUSED: batch admission dispatch failed: {exc!r}\n{traceback.format_exc()}") from exc
        raise
    finally:
        _call_corpus_accessors._local.ctx = _prev_ctx             # restore the caller's exact context (never leak the submit intent)
    print(f"[submit_gate] SUBMITTED batch {b.id} (projected ${est['cost']:,.2f}). "
          f"Verify after: reconcile_openai_spend.py --estimate {est['cost']:.2f}")
    return AcceptedBatchIdWithMissingCapRecord(b.id) if cap_record_errors else b.id


def _assign_batch_ordinals(tasks):
    """Assign identity before sharding, so each shard preserves the whole-set ordinal."""
    from ...work_integrity import WorkIntegrityProof
    items = [{**task, "custom_id": str(task.get("custom_id", "task-%d" % i))}
             if isinstance(task, dict) else {"custom_id": "task-%d" % i, "content": task}
             for i, task in enumerate(tasks or [])]
    ids = [task["custom_id"] for task in items]
    WorkIntegrityProof("batch-custom-id-uniqueness").assert_work_partition(ids, [ids])
    return items


def _fan_submit_shards(items, shard_size, cap_dollars, submit_one):
    """Fan a task list into shards of `shard_size` and submit each as its OWN batch, so a STALL in one shard never
    blocks the others (the partial-settle twin at collect then settles whatever has landed and names the rest).
    Returns {batch_ids, requests, shards, errors, error}: a LIST of batch ids (one per shard that submitted), the
    total request count, and per-shard errors NAMED (never a silent partial). The caller's `cap_dollars` is DIVIDED
    across shards (cap/n) so the whole fan stays within the authorized TOTAL, never n× it. A DELIBERATE stop (a cap
    refusal raised by a shard's submit) PROPAGATES — the fan halts rather than submitting a partial, surprise-billed set."""
    shards = [items[i:i + shard_size] for i in range(0, len(items), shard_size)]
    per_cap = (float(cap_dollars) / len(shards)) if cap_dollars is not None else None
    batch_ids, errors, total = [], [], 0
    for idx, shard in enumerate(shards):
        r = submit_one(shard, per_cap)               # recurses the single-batch submitter (shard_size left None)
        total += int(r.get("requests") or 0)
        if r.get("error"):
            errors.append(f"shard {idx} ({len(shard)} tasks): {r['error']}")
        if r.get("batch_id"):
            batch_ids.append(r["batch_id"])
    return {"batch_ids": batch_ids, "requests": total, "shards": len(shards),
            "errors": errors, "error": ("; ".join(errors) or None)}


def submit_chat_tasks(tasks, model, *, system=None, schema=None, reasoning="minimal", max_out=None,
                      cap_dollars=None, submit=True, intent=None, metadata=None, preflight=True, shard_size=None,
                      force=False, avg_out_tokens=None):
    """Submit a list of CHAT tasks to the OpenAI /v1/chat/completions Batch API (~half realtime, 24h window) — the
    first-class chat BATCH submitter (the chat analogue of adapters.embed_batch), and the callable that wires
    route_economics' / bulk_delegate's BATCH leg to a real submission. Each task is a prompt STRING (custom_id auto
    = 'task-<i>') OR a {custom_id, content[, system, schema, schema_name]} dict. Builds the request .jsonl through the
    ONE models.apply_call_params authority (build_chat_batch_jsonl — so it can never send a model-wrong param), then
    ESTIMATE→cap→submit through guarded_submit (the SAME chokepoint every batch passes; cap_dollars enforced). Returns
    {batch_id, jsonl, requests, error}; submit=False estimates + writes only ($0). Collect later with its SETTLE twin
    callio.collect_chat_tasks(batch_id, intent, model) — results keyed by custom_id (or stream callio.guarded_collect
    directly). OpenAI-only (the OpenAI Batch API serves only OpenAI ids); a non-OpenAI model returns a clear error
    (the lane fan runs it instead), never a silent metered fallback. `metadata` is forwarded to the created batch —
    batch_tracker.submit_offload stamps its deterministic offload key there for exactly-once de-duplication."""
    import json as _json
    import os as _os
    import tempfile as _tf
    from . import execution_accessors
    items = _assign_batch_ordinals(tasks)
    if submit and items:
        bulk_resilience.require_resilient(len(items), chunked=shard_size is not None and 0 < shard_size < len(items),
                                          checkpointed=False, force=force, where="submit_chat_tasks",
                                          min_units=config._cfg_get("bulk", "resilience_min_units", None))
    if shard_size and shard_size > 0 and len(items) > shard_size:   # fan into shards → a LIST of batch ids (not one)
        return _fan_submit_shards(items, shard_size, cap_dollars, lambda shard, cap: submit_chat_tasks(
            shard, model, system=system, schema=schema, reasoning=reasoning, max_out=max_out,
            cap_dollars=cap, submit=submit, intent=intent, metadata=metadata, preflight=preflight,
            force=force, avg_out_tokens=avg_out_tokens))
    base = {"batch_id": None, "jsonl": None, "requests": len(items), "error": None}
    if not items:
        return base
    prov = execution_accessors.resolve_provider_for(model)
    if prov != "openai":
        return {**base, "error": "chat batch is OpenAI-only (the /v1/chat/completions Batch API serves only OpenAI "
                "ids); got %r (provider %r) — run it on the lane fan / realtime instead." % (model, prov)}
    model, substitution_notice = resolve_batch_successor(model)
    # Set the intent CONTEXT for the WHOLE submission, exactly as the realtime adapters.call path does — so EVERY
    # record of this submit attributes to the caller's intent, not '(none)': the build-time models.resolve_effort
    # discovery probes, the gate's provisional batch row, and the http_capture control-plane events. Restored in the
    # finally so the intent never leaks into a later call on this thread.
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    if submit and intent and not config.disabled():
        from ...manage.admission import admission_accessors as _g
        _g.resolve_refuse_opted_out_capped_intent(intent)
    _prev_ctx = dict(_call_corpus_accessors.resolve_calls_current())
    estimate_result = {}
    _call_corpus_accessors._local.ctx = {**_prev_ctx, "batch_estimate_result": estimate_result}
    if substitution_notice:
        snapshot = dict(_prev_ctx.get("routing_snapshot") or {})
        snapshot["substitution_notice"] = substitution_notice
        _call_corpus_accessors.resolve_calls_set_context(routing_snapshot=snapshot)
    if intent:
        _call_corpus_accessors.resolve_calls_set_context(intent=intent)
    tasks_path = None
    try:
        fd, tasks_path = _tf.mkstemp(prefix="spendguard-batch-tasks-", suffix=".jsonl")   # FRESH temp — never a caller path
        with _os.fdopen(fd, "w") as fh:
            for i, t in enumerate(items):
                if isinstance(t, dict):
                    row = {"custom_id": str(t.get("custom_id", "task-%d" % i)), "content": str(t.get("content", ""))}
                    for k in ("system", "schema", "schema_name"):
                        if t.get(k) is not None:
                            row[k] = t[k]
                else:
                    row = {"custom_id": "task-%d" % i, "content": str(t)}
                fh.write(_json.dumps(row) + "\n")
        req_path, n = build_chat_batch_jsonl(tasks_path, model, system=system, max_out=max_out,
                                             reasoning=reasoning, schema=schema)
        bid = guarded_submit(req_path, model, cap_dollars, batch=True, submit=submit,
                             endpoint="/v1/chat/completions", intent=intent, metadata=metadata,
                             preflight=preflight, force=force, avg_out_tokens=avg_out_tokens,
                             substitution_notices=(substitution_notice,))
        result = {**base, "batch_id": bid, "jsonl": req_path, "requests": n}
        if substitution_notice:
            result["substitution_notice"] = substitution_notice
        if getattr(bid, "cap_record_missing", False):
            result["cap_record_missing"] = True
        if estimate_result:
            result["estimate"] = estimate_result
        return result
    except Exception as e:
        import spendguard.manage.admission.admission_accessors as _g
        if isinstance(e, _g.resolve_deliberate_stop_types()):
            raise                                    # a cap refusal HALTS — never a silent partial submission
        return {**base, "error": str(e)[:200]}
    finally:
        _call_corpus_accessors._local.ctx = _prev_ctx                # restore the caller's exact context (never leak the submit intent)
        if tasks_path is not None:
            try:
                _os.unlink(tasks_path)               # the request envelope (req_path) is the durable artefact, not this
            except OSError:
                pass


# The Anthropic Message Batches API limit: 100,000 requests OR 256 MB per batch, whichever is reached first (grounded
# from the Anthropic docs, 2026-09). Used as the DEFAULT request ceiling; a caller passes a tighter one for blast
# radius, and the per-$ `cap_dollars` is the real spend bound. (The 256 MB size limit is provider-enforced at create.)
_ANTHROPIC_BATCH_REQUEST_CAP = 100_000


def build_message_batch_requests(tasks, model, *, system=None, max_out=None, schema=None, schema_name="result", effort=None):
    """Build the INLINE request list for the Anthropic Message Batches API FROM an in-memory task list — the Anthropic
    twin of build_chat_batch_jsonl. Unlike OpenAI (a .jsonl FILE uploaded first), Anthropic takes requests INLINE:
    a list of {custom_id, params}, where params is a full Messages body. Returns (requests, n).

    Each task is a prompt STRING (custom_id auto = 'task-<i>') OR a {custom_id, content[, system, schema, schema_name]}
    dict. Same discipline as the OpenAI builder: the per-request body is built through the ONE models.apply_call_params
    authority (dialect='anthropic') so a caller can never send a model-wrong param; `custom_id` is preserved VERBATIM
    (the caller's mapping key, returned on each result line); `system` rides the Anthropic TOP-LEVEL `system` param
    (NOT a system-role message — that is the Messages-API shape); structured output rides the SAME
    json_schema_request('anthropic', …) selection the realtime path uses: a catalog-permitted forced tool,
    JSON output, or a full-schema prompt with local validation when the grammar cannot preserve the shape.
    A task may override system/schema/schema_name; absent keys fall back to the shared
    arguments. spendguard OWNS the output budget: max_tokens is adapters.output_budget(model) (the model CEILING — and
    Anthropic REQUIRES max_tokens, so it is always present), the caller's `max_out` is warned+ignored (billed on ACTUAL
    tokens, so the ceiling is free and no reasoning/JSON reply can silently truncate). Refuses a non-Anthropic model
    and a task with no content — fail-closed, never a silent drop."""
    from ... import models
    from . import execution_accessors
    prov = execution_accessors.resolve_provider_for(model)
    if prov != "anthropic":
        raise ValueError(f"build_message_batch_requests: the Anthropic Message Batches API serves only Anthropic "
                         f"models; got {model!r} (provider {prov!r}). Use build_chat_batch_jsonl / the lane fan instead.")
    if max_out:
        execution_accessors.resolve__warn_once_caller_maxtokens("msgbatch:" + str(model), int(max_out))   # caller max_out ignored — warned once
    out_cap = execution_accessors.resolve_output_budget(model)
    requests = []
    for i, t in enumerate(tasks or []):
        if isinstance(t, dict):
            cid = str(t.get("custom_id", "task-%d" % i))
            content = t.get("content")
            t_system, t_schema, t_name = t.get("system", system), t.get("schema", schema), t.get("schema_name", schema_name)
            t_effort = t.get("effort", effort)
        else:
            cid, content = "task-%d" % i, t
            t_system, t_schema, t_name = system, schema, schema_name
            t_effort = effort
        if content is None:
            raise ValueError('each batch task must be a prompt string or a {"custom_id","content"[,…]} object; '
                             'got one with no "content"')
        raw_model = model.split(":", 1)[1] if ":" in model else model   # the vendor API takes the BARE id; the full
        #   spendguard id ('anthropic:claude-haiku-4-5') 404s as a model name — the SAME strip every realtime path does
        #   (adapters._call_once). apply_call_params below still receives the FULL id for its fact/pricing lookups.
        params = {"model": raw_model, "max_tokens": out_cap, "messages": [{"role": "user", "content": str(content)}]}
        if t_system:
            params["system"] = t_system        # Anthropic: system is a TOP-LEVEL param, not a system-role message
        if t_effort is not None:
            params["output_config"] = {"effort": t_effort}
        models.apply_call_params(model, params, dialect="anthropic")
        if t_schema is not None:
            # The helper calls the same schema builder as realtime and eval;
            # its prompt fallback is inserted into this row's user message.
            from .vendor_call import merge_anthropic_batch_schema
            merge_anthropic_batch_schema(params, t_schema, t_name, raw_model)
        requests.append({"custom_id": cid, "params": params})
    if not requests:
        raise ValueError("no tasks to submit (each task = a prompt string or a {custom_id, content} object)")
    return requests, len(requests)


def submit_message_batch(tasks, model, *, system=None, schema=None, max_out=None, expected_out_tokens=None, effort=None,
                         cap_dollars=None, submit=True, request_cap=_ANTHROPIC_BATCH_REQUEST_CAP, intent=None,
                         preflight=True, shard_size=None, force=False):
    """Submit a list of tasks to the Anthropic Message Batches API (~half realtime, 29-day result window) — the
    Anthropic twin of submit_chat_tasks, and the Messages-API half of spendguard's batch surface. Each task is a prompt
    STRING (custom_id auto = 'task-<i>') OR a {custom_id, content[, system, schema, schema_name]} dict. Builds the
    INLINE requests through the ONE models.apply_call_params authority (build_message_batch_requests), ESTIMATES $0 via
    gate.resolve_estimate_message_batch (the SAME estimator the gate re-runs at create — no drift), REFUSES over the cap, then
    submits via client.messages.batches.create — which the gate intercepts (_gate_anthropic) for the global/daily/monthly
    + per-batch caps AND the provisional batch-cost row (attributed to `intent` via the recording context set here).
    Returns {batch_id, requests, estimate, error}; submit=False estimates only ($0). Collect with its SETTLE twin
    callio.collect_message_batch(batch_id, intent, model).

    COST ESTIMATE BASIS (the authorization number) is what the job will PLAUSIBLY emit, NOT the ceiling we send: the
    MEASURED per-intent output (seeded as this `intent` accrues history) → a DECLARED `expected_out_tokens` (per request)
    → the ceiling, named honestly in est['out_basis']. `expected_out_tokens` lets a caller who has measured their output
    authorize a cold-intent job without the ceiling's ~100x over-statement; `max_out` informs NEITHER the send (spendguard
    sends the ceiling, billed on ACTUAL tokens) NOR the estimate, so a passed max_out is pointed at expected_out_tokens.

    DUAL CAP, named: the result states BOTH the caller `cap_dollars` AND the global GATE_CAP and WHICH one bound — so a
    pass here can't be followed by a surprise gate refusal citing the other. A genuinely runaway request set is still
    caught by the gate's SEPARATE worst-case (ceiling) guard. REFUSE, NEVER DEGRADE: over a cap the result carries the
    estimate + a REFUSED error and NO batch is created; a gate refusal at create PROPAGATES — never a silent realtime
    fallback. Anthropic-only; a non-Anthropic model returns a clear error.

    Unlike OpenAI there is NO `metadata` parameter: Anthropic batches carry no server-side metadata, so the
    exactly-once offload key (batch_tracker) rides each request's custom_id instead — see batch_tracker.submit_offload."""
    from . import execution_accessors
    items = _assign_batch_ordinals(tasks)
    if submit and items:
        bulk_resilience.require_resilient(len(items), chunked=shard_size is not None and 0 < shard_size < len(items),
                                          checkpointed=False, force=force, where="submit_message_batch",
                                          min_units=config._cfg_get("bulk", "resilience_min_units", None))
    if shard_size and shard_size > 0 and len(items) > shard_size:   # fan into shards → a LIST of batch ids (not one)
        return _fan_submit_shards(items, shard_size, cap_dollars, lambda shard, cap: submit_message_batch(
            shard, model, system=system, schema=schema, max_out=max_out, expected_out_tokens=expected_out_tokens,
            effort=effort,
            cap_dollars=cap, submit=submit, request_cap=request_cap, intent=intent, preflight=preflight,
            force=force))
    base = {"batch_id": None, "requests": len(items), "estimate": None, "error": None}
    if not items:
        return base
    prov = execution_accessors.resolve_provider_for(model)
    if prov != "anthropic":
        return {**base, "error": "message batch is Anthropic-only (the Message Batches API serves only Anthropic ids); "
                "got %r (provider %r) — run it on submit_chat_tasks (OpenAI) / the lane fan instead." % (model, prov)}
    if max_out and not expected_out_tokens:          # max_out informs neither the send nor the estimate — point at the real knob
        print(f"[submit_gate] max_out={max_out} informs NEITHER the send (spendguard sends the model ceiling, billed on "
              f"ACTUAL tokens) NOR the cost estimate. To inform the ESTIMATE for authorization, pass "
              f"expected_out_tokens=<measured per-request output>.", file=sys.stderr)
    # Set intent + the DECLARED output on the recording CONTEXT for the whole submit, so the gate's provisional row (fired
    # inside the gated create) attributes to intent AND the gate's at-create estimate uses the same declared basis.
    # Restored in the finally so neither leaks into a later call on this thread.
    import spendguard.manage.admission.admission_accessors as gate
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    _prev_ctx = dict(_call_corpus_accessors.resolve_calls_current())
    _call_corpus_accessors.resolve_calls_current().pop("batch_expected_out", None)
    _call_corpus_accessors.resolve_calls_set_context(intent=intent, batch_expected_out=expected_out_tokens, defer_batch_booking=True)
    try:
        requests, n = build_message_batch_requests(items, model, system=system, max_out=max_out, schema=schema,
                                                   effort=effort)
        est = gate.resolve_estimate_message_batch(requests, intent=intent, declared_out=expected_out_tokens)
        out = {**base, "requests": n, "estimate": est}
        global_cap = gate.resolve__cap()                      # the global GATE_CAP — named alongside the caller cap so neither surprises
        print(f"[submit_gate] {n:,} req · batch · anthropic · in={est['in_tok']:,} out={est['out_tok']:,} "
              f"({est.get('out_basis', '?')}) -> ${est['cost']:,.2f}  "
              f"(caps: caller {('$%.2f' % cap_dollars) if cap_dollars is not None else '—'} · global ${global_cap:.0f})")
        if n > request_cap:
            return {**out, "error": f"REFUSED: {n:,} requests > request_cap {request_cap:,} (chunk it; the Anthropic "
                    f"batch limit is 100,000 requests / 256 MB)."}
        # BOTH caps, and which binds (Part 4). est['cost'] is the REALISTIC basis (out_basis), never the ceiling.
        binding = None
        if cap_dollars is not None and est["cost"] > cap_dollars:
            binding = ("caller cap", cap_dollars)
        elif est["cost"] > global_cap:
            binding = ("global GATE_CAP", global_cap)
        if binding:
            which, capv = binding
            other = (f"global GATE_CAP ${global_cap:.0f}" if which == "caller cap"
                     else (f"caller cap ${cap_dollars:,.2f}" if cap_dollars is not None else "no caller cap set"))
            return {**out, "error": f"REFUSED: projected ${est['cost']:,.2f} ({est.get('out_basis', '?')}) > {which} "
                    f"${capv:,.2f} [also {other}]. Declare expected_out_tokens, pack more items/request, pick a cheaper "
                    f"model, or raise the cap deliberately."}
        if not submit:
            print("[submit_gate] PASS (estimate only, submit=False).")
            return out
        # MANDATORY PRE-FLIGHT — send the FIRST inline request live and require a 2xx BEFORE messages.batches.create
        # and BEFORE booking the estimate, so a model-wrong param / unservable schema / auth / stale id surfaces as ONE
        # error, never N, and never settles as phantom spend. preflight=False bypasses deliberately.
        if preflight:
            _pf = _preflight_first_request("anthropic", requests[0] if requests else {}, "/v1/messages")
            if not _pf["ok"]:
                return {**out, "error": f"PRE-FLIGHT FAILED — NOT submitting {n:,} requests and NOT booking the "
                        f"estimate. First request preflight failed: {_pf['error']}{_pf.get('hint', '')} "
                        f"(set preflight=False to bypass deliberately)."}
        import anthropic
        client = anthropic.Anthropic(api_key=_api_key("ANTHROPIC_API_KEY"))
        # The gate (_gate_anthropic) re-estimates these inline requests (same basis), enforces the global/daily/monthly +
        # per-batch caps + the SEPARATE worst-case ceiling guard (raising SpendGateRefused — which propagates below), and
        # records the provisional batch-cost row at the realistic estimate.
        b = client.messages.batches.create(requests=requests)
        cap_record_missing = []
        def report_message_calls_failure(error):
            cap_record_missing.append(True)
            report_accepted_batch_calls_gap(b.id, _call_corpus_accessors.resolve_calls_current().get("intent"), error)
        gate.resolve_record_accepted_batch_estimate(est, on_calls_failure=report_message_calls_failure)
        print(f"[submit_gate] SUBMITTED message batch {b.id} (projected ${est['cost']:,.2f}, {est.get('out_basis', '?')}). "
              f"Collect with callio.collect_message_batch({b.id!r}, intent, {model!r}).")
        return {**out, "batch_id": b.id, **({"cap_record_missing": True} if cap_record_missing else {})}
    except Exception as e:
        import spendguard.manage.admission.admission_accessors as _g
        if isinstance(e, _g.resolve_deliberate_stop_types()):
            raise                                    # a cap refusal / deadline HALTS — never a silent realtime fallback
        return {**base, "error": str(e)[:200]}
    finally:
        _call_corpus_accessors._local.ctx = _prev_ctx                # restore the caller's exact context (never leak the submit intent)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--jsonl", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--cap", type=float, help="refuse if projected cost exceeds this $")
    ap.add_argument("--avg-out", type=float, help="measured avg output tokens/item (else uses max_tokens ceiling)")
    ap.add_argument("--realtime", action="store_true")
    a = ap.parse_args()
    est = estimate_submission_jsonl_cost(a.jsonl, a.model, batch=not a.realtime, avg_out_tokens=a.avg_out)
    print(json.dumps(est, indent=2))
    # `is not None`, NOT truthiness: `--cap 0` is the STRICTEST cap a user can express ("refuse any spend"),
    # and `if a.cap` read it as "no cap set" and passed everything. guarded_submit() a few lines up already
    # got this right with `is not None`, so the library refused what its own CLI waved through.
    if a.cap is not None and est["cost"] > a.cap:
        print(f"\nWOULD REFUSE: ${est['cost']:,.2f} > cap ${a.cap:,.2f}")
        sys.exit(2)
    print(f"\nWOULD PASS (cap ${a.cap if a.cap else 'none'}).")


if __name__ == "__main__":
    main()


from . import execution_accessors as _execution_accessors

_execution_accessors.set__count_tokens_resolver(lambda *a, **k: _count_tokens(*a, **k))
_execution_accessors.set_submit_chat_tasks_resolver(lambda *a, **k: submit_chat_tasks(*a, **k))
_execution_accessors.set_submit_message_batch_resolver(lambda *a, **k: submit_message_batch(*a, **k))
