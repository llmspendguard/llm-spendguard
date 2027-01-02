"""spend_gate — global pre-submit cost gate for BOTH OpenAI and Anthropic batches.

Installed via the venv's sitecustomize.py, so EVERY script run in this venv (all 211
submitters + future ones) is gated with zero per-script edits. It estimates each
batch's cost from its content (canonical pricing.py), logs every submission, and
HARD-STOPS a single batch projected over the cap — then, if interactive, asks
whether to allow it anyway (so you can override and "find a better way" next time).

Design for safety on a live submit path:
  * Batch estimate and cap-check errors refuse the submission, unless explicitly forced.
  * SQLite busy/locked errors in accepted-batch recording alone fail open.
  * Env knobs (read per-call, so tunable per process):
      GATE_CAP=<dollars>   per-batch cap (default 75)
      GATE_DISABLE=1       skip the gate entirely
      GATE_ALLOW=1         allow over-cap without prompting (intentional big runs / non-interactive)
  * Conservative estimate: input via tiktoken, output via each request's max_tokens
    ceiling -> over-estimates -> fails safe.

Audit trail: data/spend_audit/gate_log.jsonl (one line per submission, with decision).
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors
from . import admission_accessors as _admission_accessors
from .admission_accessors import (
    resolve_extract_raw_http_usage as extract_raw_http_usage,
    resolve_retain_usage_record as retain_usage_record,
    resolve_retained_usage_record as retained_usage_record,
)
import io
import contextvars
import math
import sqlite3
import os, sys, json, functools, datetime, time, threading, inspect

from ... import pricing
from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
_calls = None
_BATCH_RECORDING_TRANSIENT_SQLITE_CODES = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _set_gate_calls_module_contract(calls_module_contract):
    global _calls
    _calls = calls_module_contract


_call_corpus_accessors.register_calls_module_contract_consumer(
    _set_gate_calls_module_contract
)
from ...config import LOG, FLAG, cap as _cap, disabled as _disabled, allow as _allow
from ...emit import emit as _emit
from .gate_event_sink import set_gate_event_sink
from .spend_refusal_error import (EffortNotHonored, MeteredCallRefused,  # noqa: F401  (public compatibility re-exports)
                                  ModelSelectionContractRefused, SpendGateRefused)
#                                                    break the job_fingerprint→gate import cycle; identity preserved


def admission_prompt_is_interactive():
    """Return whether this call has both a human TTY and no background dispatch."""
    from ..token_operations import current_durable_execution_id
    return bool(threading.current_thread() is threading.main_thread()
                and sys.stdin is not None and sys.stdin.isatty()
                and current_durable_execution_id() is None)


def _prompt_text(kw):
    parts = []
    if kw.get("system"):
        parts.append(str(kw["system"]))
    for m in (kw.get("messages") or []):
        c = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
        parts.append(c if isinstance(c, str) else json.dumps(c, default=str))
    return "\n".join(parts)


def _output_text(result):
    try:
        ch = getattr(result, "choices", None)
        if ch:
            return ch[0].message.content or ""
        cont = getattr(result, "content", None)
        if cont:
            # A forced-tool / `schema` answer arrives in a tool_use block's `input`, NOT a text block. Reading only
            # text (the prior behavior) returned "" and recorded a clean structured success as an EMPTY output_snip —
            # the SAME trap adapters._call_once guards at the caller (L~1477). Prefer text; else the tool_use input.
            txt = "".join(getattr(b, "text", "") for b in cont if getattr(b, "type", None) == "text")
            if txt:
                return txt
            _tu = [b for b in cont if getattr(b, "type", None) == "tool_use"]
            if _tu:
                import json as _json
                return _json.dumps(getattr(_tu[0], "input", {}))
    except Exception:
        pass
    return ""


def _finish(result):
    try:
        ch = getattr(result, "choices", None)
        if ch:
            return getattr(ch[0], "finish_reason", None)
        details = getattr(result, "incomplete_details", None)
        return getattr(result, "stop_reason", None) or getattr(details, "reason", None)
    except Exception:
        return None


def _call_orig(orig, self, a, kw):
    """Run the REAL SDK call with the raw-HTTP layer suppressed — the SDKs ride httpx underneath, and
    without this flag http_capture would record every gated SDK call a second time."""
    from ... import http_capture
    tok = http_capture.in_sdk_call.set(True)
    try:
        return orig(self, *a, **kw)
    except Exception as error:
        _account_sdk_error(error, kw)
        raise
    finally:
        http_capture.in_sdk_call.reset(tok)


async def _call_orig_async(orig, self, a, kw):
    from ... import http_capture
    tok = http_capture.in_sdk_call.set(True)
    try:
        return await orig(self, *a, **kw)
    except Exception as error:
        _account_sdk_error(error, kw)
        raise
    finally:
        http_capture.in_sdk_call.reset(tok)


def provider_error_usage(error):
    """Read provider-declared usage from an SDK error's structured response carriers."""
    bodies = [getattr(error, "body", None)]
    response = getattr(error, "response", None)
    if response is not None:
        try:
            bodies.append(response.json())
        except (ValueError, AttributeError):
            pass
    for body in bodies:
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                continue
        usage = extract_raw_http_usage(body)
        if usage is not None:
            return body, usage
    return None


def account_provider_error_usage(error, model, kw):
    """A charged error is terminal and uses the same exactly-once writer as a completed reply."""
    retained = retained_usage_record(error)
    if retained:
        return retained
    reported = provider_error_usage(error)
    if reported is None:
        return {}
    body, (reported_model, in_tok, out_tok) = reported
    used = reported_model or model
    from ...store.reference_data import model_record
    record = model_record(used) or {}
    if (record.get("capabilities") or {}).get("mode") == "embedding" and out_tok is None:
        out_tok = 0  # The declared embedding kind generates no output tokens.
    usage = body["usage"]
    call_id = _record_rt(used, kw, in_tok, out_tok,
                        cached=usage.get("cache_read_input_tokens", 0),
                        cache_creation=usage.get("cache_creation_input_tokens", 0),
                        basis=budget_basis_billed())
    amount, price_basis = ((None, None) if out_tok is None else
        pricing.estimated_model_token_cost(used, _provider_of(used), in_tok, out_tok))
    notice = "The vendor reported usage on this error; it was accounted once and was not retried."
    error.args = (str(error) + "; " + notice,)
    if hasattr(error, "message"):
        error.message += "; " + notice
    return retain_usage_record(error, {"_usage_recorded": True, "usage_call_id": call_id,
        "in_tok": in_tok, "out_tok": out_tok, "cost": None if price_basis else amount,
        "usage_notice": notice})


def _account_sdk_error(error, kw):
    try:
        return account_provider_error_usage(error, kw.get("model"), kw)
    except Exception as accounting_error:
        _gate_warn_once(f"[spend_gate] error usage accounting failed: {accounting_error}")


def budget_basis_estimate():
    from . import budget
    return budget.BASIS_ESTIMATE


def budget_basis_billed():
    from . import budget
    return budget.BASIS_BILLED


import threading as _threading
_rm_local = _threading.local()           # per-thread nesting depth of refuse_metered() blocks — a CM's natural scope is
#                                          its own thread's dynamic extent (no shared global to race); env covers process


def _refuse_metered_active():
    """True when metered API calls must be refused — inside a refuse_metered() block ON THIS THREAD, OR (process-wide,
    all threads) via env SPENDGUARD_REFUSE_METERED. A SAFETY switch, so it FAILS CLOSED on an ambiguous env value:
    unset/empty → off; an EXPLICIT off-value ('0'/'false'/'no'/'off') → off; ANY OTHER set value ('1','true','yes',
    'on','enabled','True', …) → ON (a refuse-switch that fell open on an unrecognised value would allow the very spend
    it exists to prevent). GATE_ALLOW=1 does NOT override it — a deliberate 'prove $0' guarantee, not a cap."""
    import os as _os
    if getattr(_rm_local, "depth", 0) > 0:          # this thread is inside a refuse_metered() block
        return True
    v = (_os.getenv("SPENDGUARD_REFUSE_METERED") or "").strip().lower()
    return bool(v) and v not in ("0", "false", "no", "off")


class _RefuseMetered:
    """Context manager for refuse_metered(): a per-thread DEPTH COUNTER (thread-local, so no cross-thread race and no
    shared global), correct under nesting — refuse is active while this thread's depth>0. Whole-process coverage
    (including worker threads, e.g. a fan-out pool) is the env's job, documented on refuse_metered()."""
    def __enter__(self):
        _rm_local.depth = getattr(_rm_local, "depth", 0) + 1
        return self

    def __exit__(self, *a):
        _rm_local.depth = max(0, getattr(_rm_local, "depth", 0) - 1)
        return False


def refuse_metered():
    """`with spendguard.gate.refuse_metered(): ...` — every metered API call ON THIS THREAD inside the block raises
    MeteredCallRefused, while $0 subscription lanes still run. For whole-process coverage (all threads / worker pools),
    set env SPENDGUARD_REFUSE_METERED=1 instead. Either way, guarantees no metered spend without a cap."""
    return _RefuseMetered()


def deliberate_stop_types():
    """The exception types that are a DELIBERATE stop — a spend refusal (SpendGateRefused and its subclasses, which
    now include crossllm.BudgetRefused) OR a drawn-on-purpose dispatch deadline (dispatch.DispatchTimeout) — and so
    must PROPAGATE through any fail-open / degrade / error-row handler, never be downgraded to 'keep going'. Named in
    ONE place so a fail-open handler that must catch broadly can do `except Exception as e: if isinstance(e,
    gate.deliberate_stop_types()): raise` and stay correct as stop types evolve — the concept, not a tuple that
    drifts. A brand-new REFUSAL should still subclass SpendGateRefused (covered automatically); only a genuinely
    different KIND of deliberate stop (like the deadline) is enumerated here. DispatchTimeout is imported lazily to
    keep this module low in the import graph."""
    from ...bulk_resilience import BulkResilienceRefused
    types = [SpendGateRefused, BulkResilienceRefused]
    try:
        from ...dispatch import DispatchTimeout
        types.append(DispatchTimeout)
    except ImportError:
        pass
    try:
        # A refusal to produce a GROUNDED estimate is a deliberate stop too (provider_tokens / comprehend / whole_job
        # all propagate it): it must never be downgraded to 'keep going' by a fail-open estimate handler. Lazy-imported
        # to keep gate low in the import graph.
        from ...estimate_divergence import EstimateNotGrounded
        types.append(EstimateNotGrounded)
    except ImportError:
        pass
    return tuple(types)


def is_deliberate_stop(e):
    """True iff `e` IS a deliberate stop (isinstance against deliberate_stop_types) — the canonical predicate a
    fail-open handler uses to decide 'propagate, don't swallow'. One helper, so every handler tests the CONCEPT
    the same way and a new refusal subclass is covered without editing each call site. False on any hiccup (a
    genuine malfunction is not a deliberate stop)."""
    try:
        return isinstance(e, deliberate_stop_types())
    except Exception:
        return False


def _ct(text):
    try:
        import tiktoken
        return len(tiktoken.get_encoding("o200k_base").encode(text))
    except Exception:
        return max(1, len(text) // 4)


_unknown_image_fallback = contextvars.ContextVar("unknown_image_fallback", default=False)


def _content_tokens(content, provider=None, model=None):
    """Input tokens for one message's content. Delegates to content_tokens so IMAGES are counted by their
    pixels — this used to json.dumps() the blocks and count the base64 payload as text, which over-stated real
    vision batches ~25× (measured against billing) and made the cap refuse every image job. See
    content_tokens.py for the provider formulas and tests/test_content_tokens.py for the ground truth."""
    if isinstance(content, str):
        return _ct(content)
    from ... import content_tokens
    try:
        return content_tokens.count_tokens(content, provider=provider, model=model, text_tokens=_ct,
                                           allow_unknown_images=_unknown_image_fallback.get())
    except content_tokens.ImageTokenRuleMissing:
        raise
    except Exception as e:
        if _unknown_image_fallback.get():
            raise
        # THE FALLBACK IS THE BUG THIS FUNCTION EXISTS TO PREVENT. `_ct(str(content))` json-ifies the blocks
        # and counts the base64 payload as text — measured against billing, that over-states a real vision
        # batch about 25x, which is how the cap came to refuse every image job. Falling back to it is still
        # better than crashing a caller mid-run, but it is NOT a quieter version of the right answer: it is
        # the wrong answer, in the expensive direction, and silence here is what made the original bug take
        # so long to find. Say it once, per model.
        _gate_warn_once(f"[spendguard] image/PDF token counting FAILED for {model or 'this model'} "
                   f"({type(e).__name__}: {str(e)[:60]}) — falling back to counting the raw content as TEXT, "
                   f"which over-states vision payloads by roughly 25x and can make the cap refuse valid work.")
        return _ct(str(content))


_warned_once = set()


def _gate_warn_once(msg):
    """One line per distinct problem. An 800-request batch that warns 800 times is a warning nobody reads."""
    from ... import config
    config.warn_once(msg)                                # one registry; deid.py had its own copy + own set


def _expected_out(model, kw=None, body=None, sig=None):
    """(tokens, basis) — expected OUTPUT for one request, measured, never assumed to be the caller's cap.

    RETURNS 0 WITH basis='unknown' when nothing is measurable, and warns. The parenthetical here used to
    say "NEVER 0", which was not true of the code below it. Callers that take `[0]` and drop the basis get
    the warning but not the flag, so a 0 does reach their arithmetic — it is announced, not prevented. See
    expected_output.py for the precedence and why 0 is the least-bad number to hand back."""
    from ... import expected_output
    cap = None
    src = kw if kw is not None else (body or {})
    for k in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        if src.get(k):
            cap = src[k]
            break
    n, basis = expected_output.expect(model, sig=sig, max_tokens=cap)
    if basis == "unknown" and model:
        expected_output.warn_unknown(model)
    return n, basis


def _implausible_estimate(model, in_tok, requests, per_item_max=None):
    """(True, facts) when this estimate is PHYSICALLY IMPOSSIBLE, not merely large; (False, {}) otherwise.

    A request whose input exceeds the model's published context window is rejected by the provider, so an
    estimate implying one cannot describe a real submission — it describes a broken estimator. This is a rail,
    not a tuned threshold: the bound is the provider's own limit, and when we don't know the limit we say
    nothing rather than invent one.

    It exists because the base64-as-tokens bug (0.8.3) put 48,110,544 input tokens for a 10-request batch into
    a real ledger — 4.8M per request against a 1M window — and NOTHING objected. The estimate became $54.51 of
    spend that never happened, and the leak check stayed silent because it only ever looked for money that was
    MISSING, never for money that was INVENTED.

    EMBEDDINGS are the exception to per-request = in_tok/requests. A batched embeddings call (a LIST input) is ONE
    request whose tokens are the SUM of all items, but the context window applies PER ITEM — each input must fit
    8,191, the batch total need not. So for embeddings the caller passes `per_item_max` (the largest single input's
    tokens) and the bound is checked against THAT, not the sum. Without this, a legitimate 1000-string batch summing
    to 14,584 tokens read as "14,584 over 1 request > 8,191" and was wrongly quarantined.

    `facts` carries the numbers (model, limit, in_tok, requests, per_req) so callers — and tests — can act on
    values rather than parse a sentence."""
    try:
        lim = pricing.max_input_tokens(model)
    except Exception:
        lim = None
    if not lim:
        return False, {}
    if per_item_max is not None:                     # EMBEDDINGS: the window bounds each ITEM, never the batch sum
        if per_item_max <= lim:
            return False, {}
        return True, {"model": model, "limit": int(lim), "in_tok": int(in_tok), "requests": int(requests or 1),
                      "per_req": float(per_item_max),
                      "message": (f"a single embeddings input is {per_item_max:,.0f} tokens, but {model}'s context "
                                  f"window is {lim:,} — the provider rejects that ITEM. The batch SUM "
                                  f"({in_tok:,.0f}) is fine; only this one item is too big.")}
    if not requests or in_tok <= 0:
        return False, {}
    per_req = in_tok / float(requests)
    if per_req <= lim:
        return False, {}
    return True, {"model": model, "limit": int(lim), "in_tok": int(in_tok), "requests": int(requests),
                  "per_req": per_req,
                  "message": (f"{in_tok:,.0f} input tokens over {requests:,} request(s) = {per_req:,.0f} each, "
                              f"but {model}'s context window is {lim:,}. The provider would reject that, so "
                              f"the ESTIMATE is wrong — not the batch. Most often this is a payload being "
                              f"counted as text (images/PDFs count by pixels/pages: see content_tokens.py).")}


def _warn_implausible(model, in_tok, requests, per_item_max=None):
    """Shout, and say what to do. Returns the facts dict (falsy when the estimate is plausible) so callers can
    mark the record — a number we know is impossible must never enter the ledger looking like any other.
    `per_item_max` (embeddings): check the largest single input against the window, not the batch sum."""
    bad, facts = _implausible_estimate(model, in_tok, requests, per_item_max=per_item_max)
    if not bad:
        return {}
    _gate_warn_once(f"[spend_gate] IMPOSSIBLE ESTIMATE — {facts['message']}\n"
               f"  Recorded but QUARANTINED: excluded from every total, kept for audit. "
               f"See it with `spendguard quarantine --list`.")
    return facts


def _estimate_openai_jsonl(data: bytes, intent=None, declared_out=None):
    from spendguard.generate.execution import estimate_openai_batch_row
    from spendguard.platform import iter_jsonl_records
    in_tok = out = n = ceiling_out = 0
    model = None
    implausible = {}
    out_basis = "unknown"
    by_model = {}
    for line in iter_jsonl_records(data.decode("utf-8", "replace")):
        if not line.strip():
            continue
        measured = estimate_openai_batch_row(json.loads(line), intent=intent, declared_out=declared_out,
                                              allow_unknown_images=_unknown_image_fallback.get())
        row_model = measured["model"]
        model = model or row_model
        n += 1
        in_tok += measured["in_tok"]
        out += measured["out_tok"]
        ceiling_out += measured["ceiling_out"]
        out_basis = measured["out_basis"]
        slot = by_model.setdefault(row_model, [0, 0, 0, 0])
        slot[0] += measured["in_tok"]
        slot[1] += measured["out_tok"]
        slot[2] += measured["ceiling_out"]
        slot[3] = max(slot[3], measured["request_max"])
    prices = {m: pricing.batch_job_price_card(m, "openai", counts[0], counts[2])
              for m, counts in by_model.items()}
    cost = sum(pricing.price_card_token_cost(prices[m][0], counts[0], counts[1], 0, True, model=m)
               for m, counts in by_model.items())
    # WORST CASE — every request to its SEND ceiling. For the SEPARATE ceiling guard (_worst_case_check), never the estimate.
    worst_case_cost = sum(pricing.price_card_token_cost(prices[m][0], counts[0], counts[2], 0, True, model=m)
                          for m, counts in by_model.items())
    for row_model, counts in by_model.items():
        implausible = _warn_implausible(row_model, counts[0], 1, per_item_max=(counts[3] or None)) or implausible
    return dict(provider="openai", model=model, requests=n, in_tok=in_tok, out_tok=out, cost=cost,
                out_basis=out_basis, ceiling_out=ceiling_out, worst_case_cost=worst_case_cost,
                implausible=implausible, mixed_models=len(by_model) > 1,
                price_basis={m: basis for m, (_, basis) in prices.items() if basis})


def _estimate_anthropic_requests(requests, intent=None, declared_out=None):
    from ... import expected_output as _eo
    in_tok = n = 0
    skipped = 0
    model = None
    implausible = {}
    ceiling_out = 0        # Σ per-request SEND ceilings — the WORST-CASE output, for the separate ceiling guard (NOT the cost estimate)
    out = 0
    out_basis = "unknown"
    by_model = {}
    output_cache = {}
    for r in requests:
        n += 1
        params = r.get("params") if isinstance(r, dict) else getattr(r, "params", None)
        if params is None:
            raise ValueError("batch request missing params")
        g = (params.get if isinstance(params, dict) else (lambda k, d=None, _p=params: getattr(_p, k, d)))
        model = model or g("model")
        row_model = g("model")
        if not row_model:
            raise ValueError("batch request missing model")
        req_in = 0         # this request's total input (system + all messages) — must fit the window on its own
        sysp = g("system")
        if sysp:
            t = _content_tokens(sysp, provider="anthropic", model=row_model); in_tok += t; req_in += t
        for m in (g("messages") or []):
            c = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
            t = _content_tokens(c, provider="anthropic", model=row_model); in_tok += t; req_in += t
        rc = int(g("max_tokens") or 0)         # this request's SEND ceiling (what we send, billed on ACTUAL tokens)
        ceiling_out += rc
        if row_model:
            key = (row_model, rc)
            if key not in output_cache:
                output_cache[key] = _eo.batch_output_estimate(row_model, intent=intent, declared_out=declared_out, ceiling=rc)
            row_out, out_basis = output_cache[key]
            out += int(row_out)
            slot = by_model.setdefault(row_model, [0, 0, 0, 0])
            slot[0] += req_in; slot[1] += row_out; slot[2] += rc
            slot[3] = max(slot[3], req_in)
    # THE ESTIMATE BASIS (what the job will PLAUSIBLY emit) — measured(intent) → measured(model) → declared → ceiling,
    # per request × count. This is DISTINCT from the ceiling we SEND: using the ceiling as the estimate over-stated by
    # ~100x and made a $ cap unusable for authorization. out_basis names the basis honestly (no more 'caller-cap' lie).
    prices = {m: pricing.price_or_estimated_bound(m, "anthropic") for m in by_model}
    cost = sum(pricing.price_card_token_cost(prices[m][0], counts[0], counts[1], 0, True, model=m)
               for m, counts in by_model.items())
    # WORST CASE — every request runs to its SEND ceiling. Priced for the SEPARATE ceiling guard (_worst_case_check), a
    # backstop that still catches a genuinely runaway request set; NEVER the authorization estimate.
    worst_case_cost = sum(pricing.price_card_token_cost(prices[m][0], counts[0], counts[2], 0, True, model=m)
                          for m, counts in by_model.items())
    for row_model, counts in by_model.items():
        implausible = _warn_implausible(row_model, counts[0], 1, per_item_max=(counts[3] or None)) or implausible
    return dict(provider="anthropic", model=model, requests=n, in_tok=in_tok, out_tok=out, cost=cost,
                out_basis=out_basis, skipped_no_params=skipped, ceiling_out=ceiling_out, worst_case_cost=worst_case_cost,
                implausible=implausible, mixed_models=len(by_model) > 1,
                price_basis={m: basis for m, (_, basis) in prices.items() if basis})


def estimate_message_batch(requests, intent=None, declared_out=None):
    """Public, $0 estimate-only entry for an Anthropic Message Batch — the SAME estimator _gate_anthropic runs INSIDE
    client.messages.batches.create (see the gate patch table), so a caller's pre-flight estimate and per-call cap can
    never drift from the enforcement the gate applies at submit. `requests` is the inline list (each {custom_id,
    params}); `intent` keys the MEASURED output basis (per-intent learned p90), and `declared_out` is the caller's
    expected output tokens per request (the DECLARED basis). Returns {provider, model, requests, in_tok, out_tok, cost,
    out_basis, ceiling_out, worst_case_cost, …}. No network, no spend (pure token counting). _execution_accessors.resolve_submit_message_batch
    uses it for the pre-submit estimate + per-call cap; the gate re-runs it at create for the caps + the provisional row."""
    return _estimate_anthropic_requests(list(requests or []), intent=intent, declared_out=declared_out)


class GateLogWriteRefusal(BaseException):
    """Refuse a submission when its gate audit record cannot be written."""


class BatchEstimateUnavailable(SpendGateRefused):
    """A batch cannot be admitted because its cost check failed."""


def _log(rec):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        rec = dict(rec); rec["ts"] = datetime.datetime.now().isoformat(timespec="seconds")
        from spendguard.platform import gate_audit_lock
        with gate_audit_lock(LOG), open(LOG, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception as exc:
        raise GateLogWriteRefusal(f"Gate log resource write failed: {exc}") from exc
    _emit({**rec, "kind": rec.get("kind", "batch")})


set_gate_event_sink(_log)  # expose _log to modules that must not import gate — breaks the work_integrity→gate cycle


def _submit_receipt(est):
    """After the gate APPROVES a batch, show the running tally next to the estimate — the per-flow receipt for a
    submit (the gate already printed the est). Verbosity-gated, stderr, fully guarded: must NEVER affect the gate's
    decision or raise. The batch's ACTUAL cost trues up later at reconcile; this shows the est + the billed tally."""
    try:
        from ... import receipt
        if receipt.level() in ("flow", "verbose"):
            print(receipt.render_tally(), file=sys.stderr)
    except Exception:
        pass


def _calibrate_est(est):
    """Attach the LEARNED expectation to a batch estimate: {cost_p50, cost_p90, basis, n_obs}.

    `est['cost']` is a CEILING — the estimators sum each request's max_tokens as if every one runs to the limit
    (gate.py:126/147). That's the right basis for a fail-safe CAP, but it is NOT what the job will cost: real
    output fill runs ~40-55% of max_tokens, so a human reading '~$16' for a job that bills $0.60 correctly stops
    trusting the number (reported live 2026-07-16, ~27×). spendguard already learns the fill/opi/residual
    quantiles per (label, model, transport) — this reads them so the DISPLAYED number is grounded, while the
    ceiling stays the thing the cap compares. Zero spend, fully guarded: no calibration → no claim."""
    try:
        from ... import calibrate
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
        n = int(est.get("requests") or 0)
        if n <= 0 or est.get("mixed_models") or not est.get("model") or not est.get("out_tok"):
            return None
        try:
            label = (_call_corpus_accessors.resolve_calls_current().get("intent") or "").strip()
        except Exception:
            label = ""
        r = calibrate.predict_cost(label or "batch", n=n, model=est["model"], transport="batch",
                               est_in_tokens=max(1, int(est["in_tok"] / n)),
                               est_out_max=max(1, int(est["out_tok"] / n)))
        p50, p90 = r.get("p50_usd"), r.get("p90_usd")
        if p50 is None:
            return None
        return {"cost_p50": float(p50), "cost_p90": float(p90 or p50),
                "basis": r.get("level"), "n_obs": int(r.get("n_obs") or 0)}
    except Exception:
        return None                                   # never let the nicety break or delay a gate decision


def _est_cost_phrase(est):
    """The human-facing cost phrase: the LIKELY cost first (learned), the ceiling named as a ceiling, and the
    OUTPUT BASIS said out loud when it is not measured — an estimate whose output side is unknown must not
    resolve quietly to a number and slip past a cap (absence is unknown, never zero)."""
    ob = est.get("out_basis")
    tail = ""
    if ob == "unknown":
        tail = "  ⚠ output: UNKNOWN (no cap, no measured history, no published ceiling) — this is a FLOOR"
    elif ob == "model-max":
        tail = "  [output: the model's published ceiling — a true worst case; one measured run replaces it]"
    c = est.get("_cal")
    if not c:
        return f"~${est['cost']:.2f} (ceiling: every request maxing out; no learned history yet){tail}"
    return (f"~${c['cost_p50']:.2f} likely · ${c['cost_p90']:.2f} p90 "
            f"(learned from {c['n_obs']:,} obs @{c['basis']}) · ceiling ${est['cost']:.2f}{tail}")


def _decide(est):
    """Proceed (return) if under cap or allowed; raise SpendGateRefused to block. The cap compares the REALISTIC
    estimate (est['cost'], from the measured/declared basis named in est['out_basis']) — NOT the ceiling, which
    over-stated ~100x and made a cap unusable for authorization. The CEILING worst-case is enforced SEPARATELY by
    _worst_case_check (two thresholds, not one guard with the wrong number)."""
    if _refuse_metered_active():                       # 'prove $0' switch → refuse the metered batch submission
        raise MeteredCallRefused("metered submission refused (refuse_metered active): %s %s"
                                 % (est.get("provider"), est.get("model")))
    cap = _cap()
    est.setdefault("_cal", _calibrate_est(est))
    _wc = est.get("worst_case_cost")
    line = (f"[spend_gate] {est['provider']} {est.get('model')} · {est['requests']} req · "
            f"in~{est['in_tok']:,} out~{est['out_tok']:,} ({est.get('out_basis', '?')}) -> {_est_cost_phrase(est)} (cap ${cap:.0f})")
    if est["cost"] <= cap:
        _log({**est, "decision": "under_cap"}); print(line + "  OK", file=sys.stderr); _submit_receipt(est); return
    if _allow():
        _log({**est, "decision": "allowed_env"}); print(line + "  ALLOWED (GATE_ALLOW=1)", file=sys.stderr); _submit_receipt(est); return
    _proj = (f"is projected at ${est['cost']:.2f} ({est.get('out_basis', '?')}"
             + (f"; worst case ${_wc:,.2f} if every request hits the ceiling" if _wc else "") + ")")
    print(f"\n*** SPEND GATE: this single batch {_proj}, over the ${cap:.0f} cap. ***\n"
          f"{line}\nBetter first: declare expected_out_tokens · pack 25–40 items/request · use the cheaper executor · "
          f"split the scope. (raise GATE_CAP or GATE_ALLOW=1 to force.)", file=sys.stderr)
    if admission_prompt_is_interactive():
        try:
            ans = input(f"Allow this ${est['cost']:.2f} submission anyway? type 'yes' to proceed: ").strip().lower()
        except Exception:
            ans = ""
        if ans in ("yes", "y"):
            _log({**est, "decision": "allowed_prompt"}); _submit_receipt(est); return
        _log({**est, "decision": "refused_prompt"})
        from ... import guard
        guard.record_saving("block", est["cost"])     # guarded: a blocked submission's spend, prevented
        raise SpendGateRefused(f"submission refused at gate (${est['cost']:.2f} > ${cap:.0f})")
    _log({**est, "decision": "refused_noninteractive"})
    from ... import guard
    guard.record_saving("block", est["cost"])         # guarded: a blocked submission's spend, prevented
    raise SpendGateRefused(
        f"submission ${est['cost']:.2f} > cap ${cap:.0f} (non-interactive). "
        f"Set GATE_ALLOW=1 to permit this run, raise GATE_CAP, or pack/trim/cheaper-model.")


def _worst_case_cap():
    """The SEPARATE worst-case (ceiling) cap — the second of two thresholds. The per-batch cap (_cap) now bounds the
    REALISTIC estimate; this one bounds the WORST case (every request running to the model's SEND ceiling), so a
    genuinely runaway request set is still caught while a legitimate large batch — whose realistic cost is fine but
    whose ceiling-worst-case is naturally large — is not false-refused. Much higher than _cap by design. env
    SPENDGUARD_WORST_CASE_CAP → config gate.worst_case_cap → default max(GATE_CAP × 100, $10,000)."""
    from ... import config
    try:
        v = os.getenv("SPENDGUARD_WORST_CASE_CAP") or config._cfg_get("gate", "worst_case_cap", None)
        if v is not None:
            return float(v)
    except Exception:
        pass
    try:
        return max(float(_cap()) * 100.0, 10000.0)
    except Exception:
        return 10000.0


def _worst_case_check(est):
    """The ceiling guard (distinct from the per-batch cap on the realistic estimate): refuse when the WORST case — every
    request running to its SEND ceiling (est['worst_case_cost']) — exceeds _worst_case_cap. A backstop for a genuinely
    runaway request set; no-op when the estimator carried no worst_case_cost (e.g. a non-batch est). GATE_ALLOW forces
    past it, same as the per-batch cap. Raises SpendGateRefused (a deliberate stop)."""
    wc = est.get("worst_case_cost")
    if not wc or _allow():
        return
    limit = _worst_case_cap()
    if wc > limit:
        _log({**est, "decision": "refused_worst_case"})
        raise SpendGateRefused(
            f"worst-case ${wc:,.2f} (all {est.get('requests')} requests running to the model ceiling) exceeds the "
            f"worst-case cap ${limit:,.0f} — a genuinely runaway request set. (The realistic estimate is "
            f"${est.get('cost', 0):,.2f} ({est.get('out_basis', '?')}); this backstop guards the ceiling separately.) "
            f"Chunk the job, or raise SPENDGUARD_WORST_CASE_CAP deliberately.")


def _read_filelike(file):
    """Read bytes from an OpenAI files.create `file` arg WITHOUT consuming the caller's stream."""
    if hasattr(file, "read"):
        pos = file.tell() if hasattr(file, "tell") else None
        data = file.read()
        if pos is not None and hasattr(file, "seek"):
            file.seek(pos)
        return data if isinstance(data, bytes) else str(data).encode()
    if isinstance(file, (bytes, bytearray)):
        return bytes(file)
    if isinstance(file, (tuple, list)) and len(file) >= 2:
        # RECURSE. The OpenAI multipart form is (filename, content[, mime]) and `content` is routinely an
        # open file object or a BytesIO, not a path — which this handed to open() as though it were one,
        # raising TypeError out of the gate on a shape the SDK documents. Every form the function already
        # understands is handled by asking it again.
        return _read_filelike(file[1])
    if isinstance(file, str):
        with open(file, "rb") as _fh:                  # closed deterministically
            return _fh.read()
    raise TypeError(f"unhandled file type {type(file)}")


def _budget_check(cost, model, provider, kind):
    """Cross-process daily/monthly cap (only when budget.backend=sqlite). Hard stop — but ASK first
    when interactive (same as the per-batch cap); GATE_ALLOW=1 skips the prompt for big intentional runs."""
    from ... import config
    if _allow():
        return
    from . import budget
    if budget.is_reading_history():
        # Re-reading an already-billed batch is not spending, so a cap must not fire on it. Without this the
        # gate refused every call for the rest of the day over $359.63 of charges that never happened.
        return
    try:
        if config.budget_backend() != "sqlite":
            # No money ledger here: this process's spend plus the unfinished calls the calls ledger holds.
            ex = budget.unfinished_calls_exceeded(_admission_accessors.resolve_realtime_spend_total(), cost)
        else:
            ex = budget.exceeded(cost, kind="llm")  # daily/monthly cap and process-cap coverage share this door
    except SpendGateRefused:
        raise
    except Exception as budget_read_error:
        raise SpendGateRefused(f"Budget ledger read failed: {budget_read_error}") from budget_read_error
    if not ex:
        return
    from spendguard.store.spend_search.ledger_read_contracts import unfinished_exposure_of
    w, capv, proj = ex
    print(f"\n*** SPEND GATE: this call would push {w} spend to ${proj:.2f}, over the ${capv:.0f} {w} cap. ***",
          file=sys.stderr)
    if admission_prompt_is_interactive():
        try:
            ans = input(f"Allow it anyway (over the {w} cap)? type 'yes' to proceed: ").strip().lower()
        except Exception:
            ans = ""
        if ans in ("yes", "y"):
            _emit({"kind": kind, "provider": provider, "model": model, "cost": cost, "decision": f"allowed_prompt_{w}"})
            return
    _emit({"kind": kind, "provider": provider, "model": model, "cost": cost, "decision": f"refused_{w}"})
    hint = ""                                          # on_breach policy: fail-closed by default; opt-in names a $0 lane
    try:
        from ... import route_utility
        _act, _tgt, _why = route_utility.breach_decision()
        if _act == "downgrade":
            hint = f" · on_breach=downgrade → {_why}"
    except Exception:
        pass
    raise SpendGateRefused(f"{w} budget ${capv:.0f} would be exceeded (projected ${proj:.2f}). "
                           f"Raise caps.{w.replace('-', '.')}, or set GATE_ALLOW=1.{hint}"
                           f"{unfinished_exposure_of(ex).refusal_detail()}")


def _budget_record(cost, model, provider, kind, quarantine=False, basis=None, in_tok=None, out_tok=None,
                   reasoning_tok=None, price_basis=None):
    """`quarantine` marks a row the gate PROVED impossible (input > the model's context window). It is still
    written — deleting the forensic record of a bad estimate is how you lose the ability to explain the bug —
    but it is tagged so every total excludes it and the receipt can show it as what it is."""
    from ... import config
    if config.budget_backend() == "sqlite":
        from . import budget
        return budget.record_charge(provider, model, kind, cost, basis=basis,
                      conv_id=(budget.QUARANTINE_CONV if quarantine else None), in_tok=in_tok, out_tok=out_tok,
                      reasoning_tok=reasoning_tok, price_basis=price_basis)


def _meta_intent():
    """True if the current context intent is spendguard's own (spendguard:*) — segregated budget+tracking."""
    try:
        return (_call_corpus_accessors.resolve_calls_current().get("intent") or "").startswith("spendguard:")
    except Exception:
        return False


def _record_prompt_cache_saving(source, amount):
    from ... import guard
    return guard.record_saving(source, amount)


def _meta_budget_refusal(breach):
    """Word the refusal of spendguard's own calls, naming any unfinished calls counted in it."""
    from ... import config
    from spendguard.store.spend_search.ledger_read_contracts import unfinished_exposure_of
    return SpendGateRefused(f"spendguard meta budget ${config.meta_cap():.0f}/day would be exceeded "
                            f"(projected ${breach[2]:.2f}). Raise caps.meta or set GATE_ALLOW=1."
                            f"{unfinished_exposure_of(breach).refusal_detail()}")


def _meta_gate(cost, model, provider):
    """Enforce the SEPARATE meta cap + record to the meta ledger. Returns True if handled (meta)."""
    if not _meta_intent():
        return False
    from ... import budget
    if not _allow():
        ex = budget.meta_exceeded(cost)
        if ex:
            _emit({"kind": "meta", "provider": provider, "model": model, "cost": cost, "decision": "refused_meta"})
            raise _meta_budget_refusal(ex)
    budget.record_meta(provider, model, cost)
    return True


def gate_external(est_cost, service=None):
    """FAIL-CLOSED gate for a non-token EXTERNAL call — an MCP tool or a paid non-LLM API — BEFORE it is made. Raises
    SpendGateRefused when today's external spend + est_cost would breach the external cap (caps.external.daily /
    GATE_EXTERNAL_DAILY): a DELIBERATE refusal that propagates like any spend-gate block, so an instrumented tool/MCP
    wrapper that calls this is STOPPED from spending, not merely metered — spendguard's edge over observe-only tools.
    No cap set → no-op (external gating is opt-in). GATE_ALLOW=1 or a disabled gate forces through. An internal error
    fails OPEN (never break a legitimate call over a bookkeeping hiccup); only the deliberate over-cap decision raises.
    Pair with budget.record_external_cost(actual_cost, …) AFTER the call to record what it actually cost."""
    if _disabled() or _allow():
        return
    try:
        from . import budget
        ex = budget.external_exceeded(float(est_cost or 0))
    except Exception as e:
        sys.stderr.write(f"[spend_gate] WARN external gate check failed ({e}); allowing (fail-open)\n")
        return
    if ex:
        _emit({"kind": "external", "service": service, "cost": float(est_cost or 0), "decision": "refused_external"})
        raise SpendGateRefused(f"external budget ${ex[1]:.2f}/day would be exceeded (projected ${ex[2]:.2f}"
                               f"{' for ' + str(service) if service else ''}). Raise caps.external.daily, set "
                               f"GATE_ALLOW=1, or skip the call.")


def _on(name):
    return (os.getenv(name) or "").lower() in ("1", "true", "yes", "on")


def _batch1_check(est):
    """Mechanize the batch-1 discipline. Before a LARGE batch for an intent that has NO recent small/realtime test
    of the same shape, WARN (and prompt if interactive) — or hard-refuse with GATE_REQUIRE_BATCH1. The #1 batch
    waste is a prompt/tool bug a 1–5 item realtime test would have caught for ~$0; the cost cap can't see it (a
    buggy-but-cheap batch passes). Heuristic + opt-out, so it never breaks a legit job by default.

    Knobs: GATE_BATCH1_MIN (req count that counts as 'large', default 50) · GATE_BATCH1_USD (or ≥ this $, default 5)
    · GATE_BATCH1_DAYS (look-back, default 14) · GATE_REQUIRE_BATCH1 (refuse non-interactive) · GATE_NO_BATCH1 (off).
    GATE_ALLOW=1 bypasses (like the cost cap). Needs the calls corpus + an intent to reason about 'shape'."""
    if _on("GATE_NO_BATCH1") or _allow() or not _call_corpus_accessors.resolve_calls_call_recording_consent_enabled():
        return
    try:
        intent = (_call_corpus_accessors.resolve_calls_current().get("intent") or "").strip()
    except Exception:
        intent = ""
    if not intent or intent.startswith("spendguard:"):
        return                                                        # no intent to key on / our own meta → skip
    n = int(est.get("requests", 0) or 0)
    cost = float(est.get("cost", 0) or 0)
    if n < int(os.getenv("GATE_BATCH1_MIN", "50") or 50) and cost < float(os.getenv("GATE_BATCH1_USD", "5") or 5):
        return                                                        # not a 'large' batch → nothing to gate
    days = int(os.getenv("GATE_BATCH1_DAYS", "14") or 14)
    if _call_corpus_accessors.resolve_calls_tested_recently(intent, None, days):                    # any realtime test of this intent counts
        return                                                        # (a prompt/tool bug shows on any model)
    prov, mdl = est.get("provider"), est.get("model")
    est.setdefault("_cal", _calibrate_est(est))
    _c = est.get("_cal")
    _amt = (f"~${_c['cost_p50']:.2f} likely, ${est['cost']:.2f} ceiling" if _c else f"~${cost:.2f}")
    print(f"\n*** [spend_gate] BATCH-1 CHECK: a {n:,}-request '{intent}' batch ({mdl}, {_amt}) with NO "
          f"realtime/batch-1 test of this intent in the last {days}d. The #1 batch waste is a prompt/tool bug a "
          f"1–5 item realtime test catches for ~$0 — run that first (PROMPT-CHECK → batch-1). ***", file=sys.stderr)
    if admission_prompt_is_interactive():
        try:
            ans = input("Submit the full batch anyway? type 'yes' to proceed: ").strip().lower()
        except Exception:
            ans = ""
        if ans in ("yes", "y"):
            _emit({"kind": "batch", "provider": prov, "model": mdl, "cost": cost, "decision": "batch1_override_prompt"})
            return
        _emit({"kind": "batch", "provider": prov, "model": mdl, "cost": cost, "decision": "batch1_refused"})
        raise SpendGateRefused("batch-1 check: refused — test this intent on a few items (realtime) first, "
                               "or set GATE_ALLOW=1 / GATE_NO_BATCH1=1.")
    if _on("GATE_REQUIRE_BATCH1"):
        _emit({"kind": "batch", "provider": prov, "model": mdl, "cost": cost, "decision": "batch1_refused_strict"})
        raise SpendGateRefused("batch-1 check (GATE_REQUIRE_BATCH1): large batch for an intent with no prior "
                               "realtime/batch-1 test. Run a small test first, or GATE_ALLOW=1 / GATE_NO_BATCH1=1.")
    _emit({"kind": "batch", "provider": prov, "model": mdl, "cost": cost, "decision": "batch1_warned"})  # warn, allow


def _bulkgate_check(est):
    """TEST-FIRST + ESTIMATE-FIRST enforcement (defense-in-depth, universal — every installed-hook consumer gets it).
    For a bulk batch (> preview_max requests), require a FRESH estimate + verified test for its call-class sig, else
    block. Sig = the consumer's stamped est['sg_sig'] if present, else a fallback from model + intent. Default mode is
    `warn` (logs would-block, allows) so it doesn't break consumers on day one; SPENDGUARD_ENFORCE=block to enforce.
    An internal check failure propagates to the batch admission guard."""
    from . import bulkgate
    try:
        n = int(est.get("requests", 0) or 0)
        if n <= bulkgate.preview_max():
            return
        intent = ""
        try:
            intent = (_call_corpus_accessors.resolve_calls_current().get("intent") or "").strip()
        except Exception:
            pass
        if intent.startswith("spendguard:"):
            return                                                       # our own meta calls — not workload bulk
        model = est.get("model") or ""
        s = est.get("sg_sig") or bulkgate.sig(model, template_id=intent or None, prompt=est.get("prompt_sample"))
        bulkgate.check_bulk(s, model, n, float(est.get("cost", 0) or 0),
                            force=_call_corpus_accessors.resolve_calls_current().get("batch_force", False))
    except bulkgate.GateBlocked:
        raise                                                            # a real block — propagate (stops the batch)


def _decide_and_account(est):
    if _meta_gate(est["cost"], est.get("model"), est.get("provider")):   # spendguard's own use → meta cap
        return
    _batch1_check(est)            # batch-1 discipline: warn/refuse a LARGE batch for an untested intent (may raise)
    _bulkgate_check(est)          # estimate+test-first: sig-keyed flags, blocks an unestimated/untested bulk (may raise)
    _budget_check(est["cost"], est.get("model"), est.get("provider"), "batch")   # daily/monthly (sqlite)
    _decide(est)                                                                  # per-batch cap on the REALISTIC estimate (may raise)
    _worst_case_check(est)                                                        # SEPARATE ceiling guard: runaway worst-case (may raise)
    if _call_corpus_accessors.resolve_calls_current().get("defer_batch_booking"):
        return                                                        # submitter books only after provider acceptance
    try:
        calls_failure = _call_corpus_accessors.resolve_calls_current().get("batch_calls_failure")
        if calls_failure is not None:
            return record_accepted_batch_estimate(est, on_calls_failure=calls_failure)
        return record_accepted_batch_estimate(est)
    except sqlite3.OperationalError as error:
        if getattr(error, "sqlite_errorcode", None) not in _BATCH_RECORDING_TRANSIENT_SQLITE_CODES:
            raise
        print(f"[spend_gate] WARN batch recording unavailable ({error}); allowing (fail-open)", file=sys.stderr)


def record_metered_success_for_intent_caps(*args, intent=None, on_calls_failure=None, force_record=False, **kwargs):
    """Record a metered success when enabled, intent-labelled, or needed for substitution evidence.

    Otherwise leave unlabelled calls unchanged and return None.
    """
    if force_record or _call_corpus_accessors.resolve_calls_call_recording_consent_enabled() or any(
        isinstance(value, str) and value.strip()
        for value in (intent, _call_corpus_accessors.resolve_calls_current().get("intent"))
    ):
        try:
            return _call_corpus_accessors.resolve_calls_record_call(*args, intent=intent, **kwargs)
        except Exception as error:
            if on_calls_failure is None:
                raise
            on_calls_failure(error)
            return False
    return None


def record_accepted_batch_estimate(est, *, on_calls_failure=None):
    """Book a provisional batch estimate and return its ledger row ID."""
    booking_id = _budget_record(est["cost"], est.get("model"), est.get("provider"), "batch",   # ledger (sqlite)
                   quarantine=bool(est.get("implausible")), basis=budget_basis_estimate())
    snapshot = _call_corpus_accessors.resolve_calls_current().get("routing_snapshot") or {}
    booking_options = {"force_record": True} if (snapshot.get("substitution_notice") or
                                                   snapshot.get("substitution_notices")) else {}
    _admission_accessors.resolve_record_metered_success_for_intent_caps(
        est.get("provider"), est.get("model"), "batch", est["cost"], in_tok=est.get("in_tok", 0),
        out_tok=est.get("out_tok", 0), executor="api", on_calls_failure=on_calls_failure,
        **booking_options)
    return booking_id


def _warn_unknown_image_fallback(estimate, *args, **kwargs):
    token = _unknown_image_fallback.set(True)
    try:
        try:
            result = estimate(*args, **kwargs)
        except deliberate_stop_types():
            raise
        except Exception as error:
            print(f"[spend_gate] WARN UNRULED fallback estimate unavailable: {error}", file=sys.stderr)
            raise
        input_tokens = result.get("in_tok") if isinstance(result, dict) else result[1]
        print(f"[spend_gate] WARN UNRULED unknown-dimensions fallback estimate: {input_tokens} input tokens", file=sys.stderr)
        return result
    finally:
        _unknown_image_fallback.reset(token)


def _gate_openai_files(kw, args=(), *, admission=None):
    from ... import content_tokens
    from spendguard.generate.execution import UnsupportedBatchEndpoint
    if kw.get("purpose") != "batch":
        return
    # intent + a caller's declared output ride the recording CONTEXT (the submitter stamps them) → the at-create estimate
    # uses the realistic basis (measured/declared), not the ceiling, so the cap + provisional row see the plausible cost.
    try:
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
        _ctx = _call_corpus_accessors.resolve_calls_current()
        _intent, _declared = _ctx.get("intent"), _ctx.get("batch_expected_out")
    except Exception:
        _intent, _declared = None, None
    try:
        data = _read_filelike(kw.get("file"))
        est = _estimate_openai_jsonl(data, intent=_intent, declared_out=_declared)
    except pricing.PriceUnknownError as error:
        _handle_unpriced_estimate(error, surface="openai batch", batch=True)
        return
    except UnsupportedBatchEndpoint:
        raise
    except content_tokens.ImageTokenRuleMissing as error:
        _handle_unruled_image(error, batch=True)
        if getattr(error, "unknown_dimensions", False):
            try:
                est = _warn_unknown_image_fallback(_estimate_openai_jsonl, data, intent=_intent, declared_out=_declared)
            except pricing.PriceUnknownError as unpriced:
                _handle_unpriced_estimate(unpriced, surface="openai batch", batch=True)
                return
            if est is None:
                raise error
        else:
            raise
    except deliberate_stop_types():        # a spend refusal / deadline / refusal-to-ground must HALT, never fail-open
        raise
    if isinstance(_intent, str) and _intent:
        _intent_door_gate(_intent, est["cost"], est.get("provider"), est.get("model"))
    booking = _decide_and_account(est) if admission is None else admission(est)
    return est, booking


def _gate_anthropic(kw, args=()):
    from ... import content_tokens
    reqs = kw.get("requests")
    if reqs is None and args:
        reqs = args[0]
    if reqs is None:
        return
    # intent + a caller's declared output ride the recording CONTEXT (submit_message_batch stamps them), so the AT-CREATE
    # estimate uses the SAME realistic basis (measured/declared, not the ceiling) the per-call estimate did — the
    # provisional cost row + the global cap then see what the job will PLAUSIBLY emit, not a ~100x ceiling.
    try:
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
        _ctx = _call_corpus_accessors.resolve_calls_current()
        _intent, _declared = _ctx.get("intent"), _ctx.get("batch_expected_out")
    except Exception:
        _intent, _declared = None, None
    try:
        requests = list(reqs)
        est = _estimate_anthropic_requests(requests, intent=_intent, declared_out=_declared)
    except pricing.PriceUnknownError as error:
        _handle_unpriced_estimate(error, surface="anthropic batch", batch=True)
        return
    except content_tokens.ImageTokenRuleMissing as error:
        _handle_unruled_image(error, batch=True)
        if getattr(error, "unknown_dimensions", False):
            try:
                est = _warn_unknown_image_fallback(_estimate_anthropic_requests, requests, intent=_intent, declared_out=_declared)
            except pricing.PriceUnknownError as unpriced:
                _handle_unpriced_estimate(unpriced, surface="anthropic batch", batch=True)
                return
            if est is None:
                raise error
        else:
            raise
    except deliberate_stop_types():       # a spend refusal / deadline / refusal-to-ground must HALT, never be swallowed
        raise                              # into a fail-open 'allow' (DELIBERATE REFUSAL never fail-open)
    if isinstance(_intent, str) and _intent:
        _intent_door_gate(_intent, est["cost"], est.get("provider"), est.get("model"))
    _decide_and_account(est)  # per-batch cap + daily/monthly + the separate worst-case ceiling guard


# ─────────────────────────── REAL-TIME cumulative budget ───────────────────────────
# Real-time cost can't be known before the call (output tokens), so this layer ACCOUNTS
# actual usage AFTER each call (and logs it → closes the "real-time spend is invisible to
# reconcile" gap), and HARD-STOPS before the next call once per-process cumulative spend
# crosses GATE_RT_BUDGET (default $50). The runaway-loop protection (e.g. the 47,771-call balloon).
import threading as _threading, collections as _collections
from ...config import rt_budget as _rt_budget
_rt_warned = False
_rt_bypass = False        # interactive "allow rest of run's real-time calls" — bypasses ONLY the RT budget

# ── Guardrail D AT THE CALL DOOR (path-independent) ──────────────────────────────────────────────────────
# guardrail D (a running $ cap) used to live ONLY inside bulk_delegate, so a HAND-ROLLED fan (a ThreadPoolExecutor over
# _execution_accessors.resolve_call / spendrails.call) never reached it and blew past the coarse global cap — the warden 2026-09-23/24
# ~$96 gpt-5.5 overspend. spendguard is the ONE seam EVERY metered call passes through (_rt_precheck_usd), so the
# per-intent running cap is enforced HERE, on every path. Plus a velocity signal that flags a raw same-intent fan not
# issued through bulk_delegate (which is already governed by bulkgate's estimate + budget_usd).
_intent_lock = _threading.Lock()
_intent_cap_refusals = {}          # intent -> count refused by the per-intent running cap (this process)
_ungated_fans = {}                 # intent -> count of raw (non-bulk_delegate) high-velocity fan detections
_intent_call_times = {}            # intent -> deque of recent RAW metered-call monotonic ts (velocity signal)
_ungated_fan_warned = set()        # warn once per intent per process
_bulk_depth_n = 0                  # PROCESS-WIDE: >0 while any bulk_delegate fan runs (visible across its worker pool)
_FAN_WINDOW_S = 10.0               # a raw same-intent burst within this window, above preview_max, looks like a fan


def in_governed_bulk():
    """True while a bulk_delegate fan is executing (it already applies bulkgate's estimate + budget_usd), so the door
    does not count those calls as an un-gated hand-rolled fan. Process-wide (visible to the fan's worker threads)."""
    with _intent_lock:
        return _bulk_depth_n > 0


class governed_bulk:
    """The context manager bulk_delegate wraps its fan in, marking those calls ALREADY-governed for the door's
    hand-rolled-fan detector. Reentrant; process-wide count (a ThreadPoolExecutor's workers must see it); never
    suppresses an exception raised inside the block."""
    def __enter__(self):
        global _bulk_depth_n
        with _intent_lock:
            _bulk_depth_n += 1
        return self

    def __exit__(self, *exc):
        global _bulk_depth_n
        with _intent_lock:
            _bulk_depth_n = max(0, _bulk_depth_n - 1)
        return False


def intent_cap_refusals():
    """{intent: count} — per-intent running-cap refusals this process (guardrail D at the door). For admission_state."""
    with _intent_lock:
        return dict(_intent_cap_refusals)


def ungated_fans():
    """{intent: count} — raw same-intent high-velocity fans detected (NOT routed through bulk_delegate). For
    admission_state; a nudge to route bulk work through bulk_delegate so the estimate + running cap + sizing apply."""
    with _intent_lock:
        return dict(_ungated_fans)


def _warn_ungated_fan_once(intent, n):
    with _intent_lock:
        first = intent not in _ungated_fan_warned
        _ungated_fan_warned.add(intent)
    if first:
        try:
            sys.stderr.write(
                f"[spend_gate] UN-GATED FAN: {n} '{intent}' metered calls within {_FAN_WINDOW_S:.0f}s NOT via "
                f"bulk_delegate — the estimate, the per-intent running cap, and reasoning-aware sizing do not apply to "
                f"a hand-rolled fan. Route bulk work through lane_balance.bulk_delegate (or _execution_accessors.resolve_call with "
                f"reasoning='best-value').\n")
        except Exception:
            pass


def _calls_cap_applies(intent, cap=None, families=None, *, include_budget=False):
    from ... import config
    if cap is None:
        cap = config.intent_cap(intent)
    if families is None:
        families = config.matching_intent_family_caps(intent) if intent else {}
    if cap is not None or families:
        return True
    if include_budget:
        ledger_caps = (config.class_cap("llm", "daily"), config.class_cap("llm", "monthly"),
                       config.daily_cap(), config.monthly_cap())
        return (any(value is not None and math.isfinite(value) for value in ledger_caps)
                or bool(config.scoped_intent_authorizations(intent)))
    return False


def _refuse_unknown_unit_price(kind, model, variant=None):
    try:
        pricing.unit_price(kind, model, variant)
    except KeyError as error:
        _handle_unpriced_estimate(error, surface=kind, model=model)


def refuse_opted_out_capped_intent(intent):
    """Refuse an applicable calls-reading cap when its ledger is disabled."""
    if (intent and _calls_cap_applies(intent) and not _allow()
            and _call_corpus_accessors.resolve_calls_ledger_rows_opted_out()):
        raise SpendGateRefused(
            "SPENDGUARD_NO_LEDGER disables the ledger needed by the applicable intent cap; "
            "unset SPENDGUARD_NO_LEDGER or remove the cap.")


def _counted_intent_spend(label, **scope):
    """An intent's measured spend plus the estimate for its unfinished calls, and those calls."""
    from ... import config
    from spendguard.store.spend_search.ledger_read_contracts import unfinished_exposure_of
    measured = _call_corpus_accessors.resolve_calls_intent_spend(label, config.intent_cap_window_s(), **scope)
    unfinished = unfinished_exposure_of(measured)
    return measured + unfinished.estimated_usd, unfinished


def _intent_door_gate(intent, est, provider, model):
    """Guardrail D at the door for a WORKLOAD intent: (1) flag a raw high-velocity same-intent fan (telemetry, never
    raises); (2) enforce the per-intent running cap — sum this intent's ACTUAL windowed spend and REFUSE (a typed
    deliberate stop) if this call would cross the ceiling. Only the refusal propagates; the rest fails open (a cap only
    ever ADDS safety, never breaks a legitimate call on a ledger hiccup)."""
    try:
        if not in_governed_bulk():
            from . import bulkgate
            now = time.monotonic()
            with _intent_lock:
                dq = _intent_call_times.setdefault(intent, _collections.deque())
                dq.append(now)
                while dq and now - dq[0] > _FAN_WINDOW_S:
                    dq.popleft()
                n_raw = len(dq)
            if n_raw > bulkgate.preview_max():
                with _intent_lock:
                    _ungated_fans[intent] = _ungated_fans.get(intent, 0) + 1
                _warn_ungated_fan_once(intent, n_raw)
    except Exception:
        pass                                              # detection is telemetry — never break a call
    from ... import config
    families = config.matching_intent_family_caps(intent) if intent else {}
    cap = config.intent_cap(intent)
    refuse_opted_out_capped_intent(intent)
    if not _calls_cap_applies(intent, cap, families) or _allow():
        return
    from spendguard.store.spend_search.ledger_read_contracts import UnfinishedCallExposure
    from .budget import require_finite_budget_value
    try:
        spent, unfinished = _counted_intent_spend(intent) if cap is not None else (0, UnfinishedCallExposure())
        require_finite_budget_value((spent, est, spent + est))
        if cap is not None:
            require_finite_budget_value((cap,))
        for family, family_cap in families.items():
            family_spent, family_unfinished = _counted_intent_spend(family[:-1], family=True)
            require_finite_budget_value((family_spent, family_cap, family_spent + est))
            if family_spent + est > family_cap:
                import json
                import shlex
                current = dict(config._cfg_get("caps", "intent_caps", {}) or {})
                current[family] = family_spent + est
                command = "spendguard config set caps.intent_caps " + shlex.quote(json.dumps(current))
                with _intent_lock:
                    _intent_cap_refusals[family] = _intent_cap_refusals.get(family, 0) + 1
                _log({"kind": "intent_cap", "intent": intent, "family": family, "provider": provider,
                       "model": model, "cost": est, "window_spend": family_spent, "cap": family_cap,
                       "decision": "refused_intent_cap"})
                raise SpendGateRefused(
                    f"intent family {family!r}: window spend ${family_spent:.6f} + next ${est:.6f} "
                    f"exceeds cap ${family_cap:.6f} in {config.intent_cap_window_s()}s. "
                    f"Raise the family value in: {command}{family_unfinished.refusal_detail()}")
    except SpendGateRefused:
        raise
    except Exception as intent_read_error:
        raise SpendGateRefused(f"Intent budget ledger read failed: {intent_read_error}") from intent_read_error
    authorization_note = ""
    exceeded = cap is not None and spent + est > float(cap)
    for effective, authorized, phase_intents in config.scoped_intent_authorizations(intent):
        try:
            phases = [_counted_intent_spend(label) for label in phase_intents]
            cumulative = sum(phase_spent for phase_spent, _ in phases)
            require_finite_budget_value((cumulative, authorized, cumulative + est))
        except Exception as cumulative_read_error:
            raise SpendGateRefused(
                f"Cumulative intent budget ledger read failed: {cumulative_read_error}") from cumulative_read_error
        if cumulative + est > authorized:
            exceeded = True
            unfinished = UnfinishedCallExposure(call for _, phase in phases for call in phase.calls)
        if exceeded:
            authorization_note = (f" Authorized budget_usd=${authorized:g}; cumulative spend ${cumulative:.6f}. "
                                  "Raise budget_usd or re-approve the run to continue.")
            break
    if exceeded:
        with _intent_lock:
            _intent_cap_refusals[intent] = _intent_cap_refusals.get(intent, 0) + 1
        _log({"kind": "intent_cap", "intent": intent, "provider": provider, "model": model, "cost": est,
               "decision": "refused_intent_cap"})
        raise SpendGateRefused(
            f"per-intent running cap for {intent!r}: spent ${spent:.2f} + next ~${est:.2f} would exceed "
            f"${float(cap):.2f} in the last {max(1, config.intent_cap_window_s() // 3600)}h "
            f"(caps.intent_caps / GATE_INTENT_CAP_*). Raise the cap or set GATE_ALLOW=1.{authorization_note}"
            f"{unfinished.refusal_detail()}")


_now_day = _admission_accessors.resolve__now_day


_rt_flush = _admission_accessors.resolve__rt_flush


_rt_record = _admission_accessors.resolve__rt_record


def _rt_precheck(provider, model, in_tok, est_out):
    basis = None
    try:
        # pass provider: a bare model id hosted by several vendors prices to the WRONG vendor without it (pricing._vendor_qualified)
        est, basis = pricing.estimated_model_token_cost(model, provider=provider, in_tok=in_tok, out_tok=est_out) if model else (0.0, None)
        if basis:
            _gate_warn_once(f"[spend_gate] {model}: {basis}")
        _rt_precheck_usd(provider, model, est)
    except pricing.PriceUnknownError as error:
        _handle_unpriced_estimate(error, surface="realtime", model=model)
    except Exception as e:
        if is_deliberate_stop(e):
            if basis:
                e.args = (f"{e} (amount is an estimate: {basis})",)
            raise
        _refuse_realtime_estimate_failure(e)


def _rt_precheck_usd(provider, model, est):
    """The $-denominated core of the realtime precheck — token surfaces price first (_rt_precheck);
    unit surfaces (images/audio/TTS) arrive here with dollars directly."""
    global _rt_warned, _rt_bypass
    if _refuse_metered_active():                       # 'prove $0' switch → NO metered call proceeds (lanes bypass this)
        raise MeteredCallRefused("metered call refused (refuse_metered active): %s %s" % (provider, model))
    if _meta_intent():
        from ... import config as _scoped_config
        _scoped_label = _call_corpus_accessors.resolve_calls_current().get("intent")
        if _scoped_config.scoped_intent_authorizations(_scoped_label):
            _intent_door_gate(_scoped_label, est, provider, model)
    if _meta_intent():                                # spendguard's own use → separate meta cap, skip workload
        if not _allow():
            from ... import budget
            ex = budget.meta_exceeded(est)
            if ex:
                _emit({"kind": "meta", "provider": provider, "model": model, "cost": est, "decision": "refused_meta"})
                raise _meta_budget_refusal(ex)
        return
    intent = _call_corpus_accessors.resolve_calls_current().get("intent")
    intent = intent.strip() if isinstance(intent, str) else ""
    if intent and not intent.startswith("spendguard:"):
        _intent_door_gate(intent, est, provider, model)   # guardrail D at the door — path-independent; its refusal
        #                                                   MUST propagate, so it runs OUTSIDE the fail-open try below
    try:                                              # REALTIME BURST test-first gate — a loop of realtime calls is the
        from . import bulkgate                        # discouraged alternative to Batch; same estimate+test-first rule.
        if not intent.startswith("spendguard:"):
            bulkgate.check_realtime(bulkgate.sig(model or "", template_id=intent or None), model or "", est,
                                    batch_eligible=bool((_call_corpus_accessors.resolve_calls_current() or {}).get("batch_eligible")))
    except bulkgate.GateBlocked:
        raise                                         # untested burst in block mode → stop the loop
    _budget_check(est, model, provider, "realtime")   # cross-process daily/monthly cap (sqlite backend)
    spent = _admission_accessors.resolve_realtime_spend_total()   # measured only; unfinished-call estimates stay out
    projected = spent + est
    budget = _rt_budget()
    if projected <= budget or _allow() or _rt_bypass:
        return
    msg = (f"[spend_gate] REAL-TIME budget: spent ${spent:.2f} + next estimated ~${est:.2f} would exceed "
           f"${budget:.0f}/process (GATE_RT_BUDGET).")
    if admission_prompt_is_interactive():
        try:
            ans = input(msg + " Allow the rest of this run's real-time calls? type 'yes': ").strip().lower()
        except Exception:
            ans = ""
        if ans in ("yes", "y"):
            _rt_bypass = True          # bypass ONLY the RT budget — NOT the per-batch / daily / monthly caps
            return
    _emit({"kind": "realtime", "provider": provider, "model": model, "cost": est, "decision": "refused_budget"})
    raise SpendGateRefused(msg + " Raise GATE_RT_BUDGET, set GATE_ALLOW=1, or stop the loop.")


def _est_oai_chat(kw):
    _m = kw.get("model")
    return (_m,
            sum(_content_tokens(m.get("content", ""), provider="openai", model=_m)
                for m in (kw.get("messages") or []) if isinstance(m, dict)),
            _expected_out(_m, kw=kw)[0])


def _usage_bearer(result):
    """The object that actually carries `.usage`. A with_raw_response call (LegacyAPIResponse / APIResponse) has NO
    `.usage` on the wrapper — the parsed body sits behind `.parse()` (cached, so calling it here and again in the
    caller is one parse, no re-read, no stream consumption on a non-stream response). Without reaching through it, the
    act extractor reads None and the recorder falls back to the max_tokens ESTIMATE — which for a cold model is the
    published output CEILING: the deepseek 393,216-token / $0.47-per-call artifact (adapters uses with_raw_response to
    learn rate-limit headers, so EVERY compat call took this path and recorded the ceiling instead of ~16 real tokens).
    Returns the wrapper unchanged when it already has usage or cannot be parsed — never raises."""
    if getattr(result, "usage", None) is not None:
        return result
    _parse = getattr(result, "parse", None)
    if callable(_parse):
        try:
            return _parse()
        except Exception:
            return result
    return result


def _rt_reasoning_report(result):
    """Only provider-reported counts; absent thinking usage stays unknown, never estimated."""
    bearer = _usage_bearer(result)
    usage = getattr(bearer, "usage", None) or getattr(bearer, "usage_metadata", None)
    def read_reasoning_field(obj, name):
        return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
    for detail in ("output_tokens_details", "completion_tokens_details"):
        value = read_reasoning_field(read_reasoning_field(usage, detail), "reasoning_tokens")
        if value is not None:
            return int(value)
    for field in ("reasoning_tokens", "thinking_tokens", "thoughts_token_count", "thoughtsTokenCount"):
        value = read_reasoning_field(usage, field)
        if value is not None:
            return int(value)
    return None


def _act_oai_chat(result):
    u = getattr(_usage_bearer(result), "usage", None)
    return None if not u else (getattr(u, "prompt_tokens", 0) or 0, getattr(u, "completion_tokens", None))


def _est_oai_resp(kw):
    """OpenAI Responses API (client.responses.create) — the modern surface Codex + newer SDK code use. `input` is a
    string OR a list of message/items; `instructions` is the system text; the output ceiling is max_output_tokens."""
    n = 0
    _m = kw.get("model")
    instr = kw.get("instructions")
    if instr:
        n += _content_tokens(instr, provider="openai", model=_m)
    inp = kw.get("input")
    if isinstance(inp, str):
        n += _content_tokens(inp, provider="openai", model=_m)
    elif isinstance(inp, list):
        for m in inp:
            n += _content_tokens(m.get("content", m if m.get("type") == "input_image" else m.get("text", m)) if isinstance(m, dict) else str(m),
                                 provider="openai", model=_m)
    return _m, n, _expected_out(_m, kw=kw)[0]


def _act_oai_resp(result):
    u = getattr(_usage_bearer(result), "usage", None)   # Responses usage = input_tokens / output_tokens (not prompt/completion)
    return None if not u else (getattr(u, "input_tokens", 0) or 0, getattr(u, "output_tokens", None))


def _est_oai_legacy(kw):
    """LEGACY OpenAI text completions (client.completions.create) — the pre-chat endpoint. `prompt` is a string
    OR a list of strings/token-arrays; usage returns prompt_tokens/completion_tokens, so _act_oai_chat reads the
    actuals. Distinct from _est_oai_chat only because the input field is `prompt`, not `messages`."""
    _m = kw.get("model")
    p = kw.get("prompt")
    if isinstance(p, str):
        n = _content_tokens(p, provider="openai", model=_m)
    elif isinstance(p, list):
        n = sum(_content_tokens(x if isinstance(x, str) else str(x), provider="openai", model=_m) for x in p)
    else:
        n = 0
    return _m, n, _expected_out(_m, kw=kw)[0]


def _est_oai_embeddings(kw):
    """OpenAI embeddings (client.embeddings.create) — input is a string, a list of strings, or
    pre-tokenized int arrays; output tokens are always 0 (the table prices embedding out at $0)."""
    inp = kw.get("input")
    n = 0
    for item in (inp if isinstance(inp, list) else [inp]):
        if isinstance(item, str):
            n += _ct(item)
        elif isinstance(item, list):                 # already token ids — the count IS the length
            n += len(item)
        elif isinstance(item, int):
            n += 1
    return kw.get("model"), n, 0


def _embed_per_item_max(kw):
    """Largest SINGLE embeddings input, in tokens — the quantity the context window actually bounds. A list
    input to embeddings.create is a BATCH of independent documents billed by their SUM, but each document must
    fit the window on its own; this returns the biggest one so the impossibility rail checks the right thing
    (a 1000-string batch summing past 8191 is legitimate; only a single item past 8191 is not). Mirrors
    _est_oai_embeddings' per-item counting, with the one distinction the summer doesn't need: a bare list[int]
    is ONE pre-tokenized document of len() tokens, not N one-token items — so it is sized whole, not maxed to 1.
    Returns None when there is no input to size."""
    inp = kw.get("input")
    if inp is None:
        return None
    if isinstance(inp, str):
        return _ct(inp)
    if isinstance(inp, list):
        if not inp:
            return 0
        if all(isinstance(x, int) for x in inp):     # ONE pre-tokenized document: the whole list is a single item
            return len(inp)
        sizes = []
        for item in inp:                              # a BATCH: each element is its own document
            if isinstance(item, str):
                sizes.append(_ct(item))
            elif isinstance(item, list):              # a pre-tokenized document — its length is its token count
                sizes.append(len(item))
            elif isinstance(item, int):               # defensive: a stray scalar amongst non-ints counts as one
                sizes.append(1)
        return max(sizes) if sizes else 0
    return None


def _act_oai_embeddings(result):
    u = getattr(result, "usage", None)               # embeddings usage = prompt_tokens/total_tokens only
    return None if not u else ((getattr(u, "prompt_tokens", 0) or 0), 0)


def _est_anth_msg(kw):
    n = 0
    _m = kw.get("model")
    s = kw.get("system")
    if s:
        n += _content_tokens(s, provider="anthropic", model=_m)
    for m in (kw.get("messages") or []):
        c = m.get("content", "") if isinstance(m, dict) else getattr(m, "content", "")
        n += _content_tokens(c, provider="anthropic", model=_m)
    return _m, n, _expected_out(_m, kw=kw)[0]


def _act_anth_msg(result):
    u = getattr(_usage_bearer(result), "usage", None)
    return None if not u else (getattr(u, "input_tokens", 0) or 0, getattr(u, "output_tokens", None))


def _cached_in(result):
    """Cached input tokens from usage — OpenAI prompt_tokens_details.cached_tokens / Anthropic
    cache_read_input_tokens. Lets cache-audit measure the realized hit rate (the 28% lever)."""
    u = getattr(result, "usage", None)
    if not u:
        return 0
    d = getattr(u, "prompt_tokens_details", None)         # OpenAI chat.completions
    if d is not None:
        return getattr(d, "cached_tokens", 0) or 0
    d = getattr(u, "input_tokens_details", None)          # OpenAI Responses API
    if d is not None:
        return getattr(d, "cached_tokens", 0) or 0
    return getattr(u, "cache_read_input_tokens", 0) or 0  # Anthropic


def _cache_creation(result):
    """Cache-WRITE tokens from usage — Anthropic cache_creation_input_tokens (billed at CACHE_WRITE_5M_MULTIPLIER on
    the call that CREATES the cache). OpenAI's auto-cache has no separate write charge → 0. Priced so the ledger
    COUNTS the write and reconciles to the invoice (a cache-heavy call is never undercounted)."""
    u = getattr(result, "usage", None)
    return int(getattr(u, "cache_creation_input_tokens", 0) or 0) if u else 0


from .admission_accessors import UNKNOWN_PROVIDER

# THE ENFORCEMENT ANSWER, AS A FORMAT — emitted here by `doctor`, read back by `remote.verify` over SSH to
# decide whether a box may spend. Named once and shared so the printer and the parser cannot drift: they were
# four separate string literals (here, two in remote.py, and a `grep` inside the onstart snippet), which is
# how a reader could go looking for "YES" in a 24-char window and find one that doctor never wrote.
ENFORCING_MARKER = "ENFORCING HERE"
ENFORCING_YES = "YES"
ENFORCING_NO = "NO"


def _provider_of(model):
    """Which VENDOR is being billed for this model. Resolved from the registries, never inferred.

    This line used to read `"anthropic" if str(model).startswith("claude") else "openai"` — a prefix rule
    whose `else` branch can only ever name one vendor, on the realtime money path. MEASURED at the time of
    the fix: 695 ledger rows and $30.26 were recorded against OpenAI for calls that went to Moonshot
    (kimi-k3, $23.57) and z.ai (glm-5.2, $6.69), because both speak the OpenAI-compatible request shape.

    That is not a cosmetic label. `saas reconcile` compares the local ledger to provider billing PER
    PROVIDER, so the OpenAI line looked over-attributed by exactly the amount the Moonshot and z.ai lines
    were missing, and the coverage/leak verdict computed from those numbers was wrong in both directions.

    _execution_accessors.resolve_provider_for already answered this correctly for every one of those models and RAISES rather
    than guess — the fourth thing today that existed and was not on the path that needed it. The price
    table is the second source (it carries a vendor per model id from the synced catalogue). If neither
    knows, the answer is UNKNOWN_PROVIDER: a row that names no vendor can be found and fixed, while one
    that names the wrong vendor cannot even be seen."""
    m = str(model or "")
    if not m:
        return UNKNOWN_PROVIDER
    try:
        return _execution_accessors.resolve_provider_for(m)
    except Exception:
        pass
    try:
        from ... import pricing as _p
        return _p.PROVIDERS.get(m) or _p.PROVIDERS.get(_p.normalize(m)) or UNKNOWN_PROVIDER
    except Exception:
        return UNKNOWN_PROVIDER


_record_rt = _admission_accessors.resolve__record_rt


def _stream_out_estimate(model, kw, est_fn):
    """Fallback when a stream's usage couldn't be captured: size output from the call-class's MEASURED history
    (per-sig p99×1.5), capped at the max_tokens ceiling (the ceiling alone over-counts streaming 2-5x)."""
    _, in_tok, out_tok = est_fn(kw)
    try:
        from . import bulkgate
        _it = (_call_corpus_accessors.resolve_calls_current().get("intent") or "").strip()
        if not _it.startswith("spendguard:"):
            mt = bulkgate.maxtokens(bulkgate.sig(model or "", template_id=_it or None))
            if (mt.get("n") or 0) >= 5 and mt.get("p99"):
                out_tok = min(out_tok or 10 ** 9, int(mt["p99"] * 1.5))
    except Exception:
        pass
    return in_tok, out_tok


_rt_account = functools.partial(
    _admission_accessors.resolve__rt_account,
    record_rt=lambda *a, **k: _record_rt(*a, **k),
)


def _tool_fee_count(result):
    """How many PER-CALL-billed tool invocations this response carried — OpenAI Responses output items of
    type web_search_call, or Anthropic usage.server_tool_use.web_search_requests. Token usage never
    includes these fees; without this they'd only ever appear as a day-level reconcile residual."""
    n = 0
    try:
        for item in (getattr(result, "output", None) or []):
            if getattr(item, "type", None) == "web_search_call":
                n += 1
        stu = getattr(getattr(result, "usage", None), "server_tool_use", None)
        n += int(getattr(stu, "web_search_requests", 0) or 0)
    except Exception as e:
        # RETURNING THE PARTIAL COUNT UNDERSTATES A BILL. These are per-call fees the token usage never
        # includes, so a count that stops early is not "roughly right" — it is money the gate silently did
        # not charge, surfacing later only as an unexplained reconcile residual. None means UNKNOWN.
        _gate_warn_once(f"[spendguard] per-call tool fees could not be counted on a response "
                   f"({type(e).__name__}) — the fee count is UNKNOWN for it, not zero.")
        return None
    return n


_record_tool_fees = functools.partial(
    _admission_accessors.resolve__record_tool_fees,
    record_rt=lambda *a, **k: _record_rt(*a, **k),
)


_pull_usage = _admission_accessors.resolve__pull_usage


_observe_stream = functools.partial(
    _admission_accessors.resolve__observe_stream,
    record_rt=lambda *a, **k: _record_rt(*a, **k),
)


def count_received_stream_output(chunk, acc):
    """Count delivered stream fragments with the admission token counter, retaining no text."""
    def count_received_stream_fragment(fragment):
        if isinstance(fragment, str) and fragment:
            acc["received_out"] = acc.get("received_out", 0) + _content_tokens(fragment)

    for choice in getattr(chunk, "choices", None) or ():
        delta = getattr(choice, "delta", None)
        if delta is None:
            continue
        for field in ("content", "reasoning", "reasoning_content"):
            count_received_stream_fragment(getattr(delta, field, None))
        count_received_stream_fragment(getattr(getattr(delta, "function_call", None), "arguments", None))
        for tool_call in getattr(delta, "tool_calls", None) or ():
            count_received_stream_fragment(getattr(getattr(tool_call, "function", None), "arguments", None))
    event_type = getattr(chunk, "type", None)
    if event_type in ("response.output_text.delta", "response.function_call_arguments.delta",
                      "response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
        count_received_stream_fragment(getattr(chunk, "delta", None))
    elif event_type == "content_block_delta":
        delta = getattr(chunk, "delta", None)
        for field in ("text", "partial_json", "thinking"):
            count_received_stream_fragment(getattr(delta, field, None))


def _fire_once(sg):
    """Fire a stream proxy's done-callback EXACTLY once. `sg` is the shared [stream, acc, done, fired] cell; the
    fired-guard makes it idempotent, so stream exhaustion AND context-manager exit can both call it without the
    spend being recorded twice. The ONE fire-once brain both proxies share (sync + async) — it cannot drift between
    them because there is only one copy. Pinned by tests/test_gate_consolidation.py."""
    if not sg[3]:
        sg[3] = True
        sg[2]()


def _stream_proxy_attribute(sg, name):
    value = getattr(sg[0], name)
    if name != "close":
        return value

    def _finish_proxy_close():
        sg[1].setdefault("stream_end", "client_closed")
        _fire_once(sg)

    if inspect.iscoroutinefunction(value):
        async def _account_async_proxy_close(*args, **kwargs):
            try:
                return await value(*args, **kwargs)
            except BaseException:
                sg[1]["stream_end"] = "transport_error"
                raise
            finally:
                _finish_proxy_close()
        return _account_async_proxy_close

    def _account_sync_proxy_close(*args, **kwargs):
        try:
            return value(*args, **kwargs)
        except BaseException:
            sg[1]["stream_end"] = "transport_error"
            raise
        finally:
            _finish_proxy_close()
    return _account_sync_proxy_close


class _StreamProxy:
    """Sync transparent proxy over a streaming response: observe iteration (capture usage), delegate everything else
    (.response/.close/...) so the consumer sees a normal stream. Records on exhaustion OR context-manager exit."""
    def __init__(self, stream, acc, done):
        object.__setattr__(self, "_sg", [stream, acc, done, False])

    def _fire(self):
        _fire_once(object.__getattribute__(self, "_sg"))

    def __iter__(self):
        sg = object.__getattribute__(self, "_sg")
        try:
            for chunk in sg[0]:
                try:
                    _pull_usage(chunk, sg[1])     # usage capture is best-effort — NEVER let it drop a chunk
                except Exception:
                    pass
                yield chunk
            sg[1]["stream_end"] = "complete"
        except BaseException as error:
            sg[1]["stream_end"] = "client_closed" if isinstance(error, GeneratorExit) else "transport_error"
            sg[1]["usage_error"] = error
            raise
        finally:
            sg[1].setdefault("stream_end", "client_closed")
            if not sg[1].get("in_context") or sg[1]["stream_end"] == "complete":
                self._fire()

    def __enter__(self):
        sg = object.__getattribute__(self, "_sg")
        sg[0].__enter__()
        sg[1]["in_context"] = True
        return self

    def __exit__(self, *a):
        sg = object.__getattribute__(self, "_sg")
        try:
            return sg[0].__exit__(*a)
        except BaseException:
            sg[1]["stream_end"] = "transport_error"
            raise
        finally:
            sg[1]["in_context"] = False
            sg[1].setdefault("stream_end", "client_closed")
            self._fire()

    def __getattr__(self, name):
        return _stream_proxy_attribute(object.__getattribute__(self, "_sg"), name)


class _AsyncStreamProxy:
    """Async transparent proxy — same as _StreamProxy for `async for` / `async with`."""
    def __init__(self, stream, acc, done):
        object.__setattr__(self, "_sg", [stream, acc, done, False])

    def _fire(self):
        _fire_once(object.__getattribute__(self, "_sg"))

    async def __aiter__(self):
        sg = object.__getattribute__(self, "_sg")
        try:
            async for chunk in sg[0]:
                try:
                    _pull_usage(chunk, sg[1])     # usage capture is best-effort — NEVER let it drop a chunk
                except Exception:
                    pass
                yield chunk
            sg[1]["stream_end"] = "complete"
        except BaseException as error:
            sg[1]["stream_end"] = "client_closed" if isinstance(error, GeneratorExit) else "transport_error"
            sg[1]["usage_error"] = error
            raise
        finally:
            sg[1].setdefault("stream_end", "client_closed")
            if not sg[1].get("in_context") or sg[1]["stream_end"] == "complete":
                self._fire()

    async def __aenter__(self):
        sg = object.__getattribute__(self, "_sg")
        await sg[0].__aenter__()
        sg[1]["in_context"] = True
        return self

    async def __aexit__(self, *a):
        sg = object.__getattribute__(self, "_sg")
        try:
            return await sg[0].__aexit__(*a)
        except BaseException:
            sg[1]["stream_end"] = "transport_error"
            raise
        finally:
            sg[1]["in_context"] = False
            sg[1].setdefault("stream_end", "client_closed")
            self._fire()

    def __getattr__(self, name):
        return _stream_proxy_attribute(object.__getattribute__(self, "_sg"), name)


def _inject_usage(kw, est_fn):
    """For OpenAI CHAT streaming, request usage in the final chunk (stream_options include_usage) so the gate can
    CAPTURE actual tokens. Anthropic streams + OpenAI Responses carry usage natively (no injection). No-op otherwise."""
    try:
        if kw.get("stream") and est_fn is _est_oai_chat:
            so = kw.get("stream_options")
            if so is None:
                kw["stream_options"] = {"include_usage": True}
            elif isinstance(so, dict):
                so.setdefault("include_usage", True)
    except Exception:
        pass


AUTOTUNE_MIN_OBS = 30          # a call-class needs this many observed outputs before autotune trusts them
AUTOTUNE_SLACK = 1.2           # only act when the caller's cap exceeds the recommendation by this factor
_autotune_said = set()         # one suggest/apply line per (sig, mode) per process — informative, not spammy


def _autotune_mode():
    v = os.environ.get("SPENDGUARD_AUTOTUNE")
    if v is not None:
        return v.strip().lower()
    try:
        from ... import config
        return str(config._cfg_get("gate", "autotune", "suggest")).lower()
    except Exception:
        return "suggest"


def _autotune(kw, model):
    """Learned max_tokens at CALL TIME — the anti-amnesia principle applied to spend: what `spendguard
    maxtokens` measures becomes a default you can't forget. Modes (gate.autotune / SPENDGUARD_AUTOTUNE):
      off      nothing
      suggest  print the measured delta once per call-class (default — visibility, zero risk)
      apply    move a cap TO the measured p99×1.5 — in BOTH directions. Logged, visible, per-call
               override via kw autotune=False. Never adds a cap where the caller set none.

    THE TWO DIRECTIONS ARE NOT SYMMETRIC, AND ONLY ONE OF THEM IS ABOUT MONEY.
      RAISE (cap too low)  — the model is cut off mid-answer. You paid for the input and a partial output
        and got a body that does not parse: an incomplete JSON object reads as 'no findings', not as 'no
        answer'. That call is 100% waste. Measured on this ledger: 978 calls ended at max_tokens and 187 at
        length, $23.57 — 8.3% of realtime spend — with claude-sonnet-4-6 truncating 19% of the time and
        kimi-k3 20%.
      SHRINK (cap wastefully large) — saves NOTHING. Billing is on tokens GENERATED, so a cap that is never
        reached costs zero. Its only value is accurate worst-case estimates and runaway protection.

    This function used to do only the second one, and vetoed itself whenever the class had ANY truncation
    history — that is, it stood down precisely on the classes that were losing money, and acted only where
    there was none to save. A guard pointed one way, which is the same defect as a leak check that watches
    a single direction.

    Vetoes now differ by direction, because the evidence differs. A SHRINK still demands a clean class
    (>= AUTOTUNE_MIN_OBS complete outputs, zero truncations) — one truncated output after a clamp
    permanently vetoes further clamps. A RAISE treats truncations as evidence FOR acting, and needs only
    enough observations to know the size; it never exceeds the model's published output ceiling.

    Honest accounting: no counterfactual 'saving' is recorded in either direction.
    """
    mode = _autotune_mode()
    if mode not in ("suggest", "apply") or kw.pop("autotune", None) is False:
        return
    # THE SAME PARAM-NAME AUTHORITY the primary send + batch door use: operate on WHICHEVER output-cap key the request
    # already carries (tokens_param chose it per model family), NEVER the hardcoded `max_tokens`. Writing `max_tokens`
    # for a family that requires `max_completion_tokens` (gpt-5.x/6 sol/luna) made the metered realtime path 400 — the
    # exact drift the authority was unified to stop, reintroduced here. Reading the WRONG key also silently no-op'd
    # autotune for those models. Detect the present key; if neither is set there is no caller cap to tune.
    _tok_key = "max_completion_tokens" if "max_completion_tokens" in kw else "max_tokens"
    cap = kw.get(_tok_key)
    if not cap or not model:
        return
    from . import bulkgate
    intent = ""
    try:
        intent = (_call_corpus_accessors.resolve_calls_current().get("intent") or "").strip()
    except Exception:
        pass
    sig = bulkgate.sig(model, template_id=intent or None)
    # Pass `model`: for a reasoning model the recommend is floored at the reasoning-inclusive estimate, so SHRINK can
    # never clamp its budget down to a visible-answer p99 (the honestreview-judge-to-7-tokens spiral).
    b = bulkgate.maxtokens(sig, cap, model=model)
    if not b:
        return
    rec = int(b.get("recommend") or 0)
    if rec <= 0:
        return
    complete, cut = int(b.get("n") or 0), int(b.get("n_truncated") or 0)
    p95 = int(b.get("p95") or 0)

    # THE 32K OUTPUT FLOOR IS THE LAW (_execution_accessors.TOKEN_FLOOR / pricing.OUTPUT_FLOOR) — the SAME floor output_budget
    # sends on the metered path. A send cap is billed on tokens GENERATED, so raising it is ALWAYS free and the only
    # failure mode is a cap set too LOW (it truncates). So no autotuned cap — in EITHER direction — may sit below the
    # floor, clamped DOWN only by the model's OWN published max when that is lower (never past what the endpoint will
    # accept). This single invariant makes the visible-output p99 spiral impossible: a cap of 7 can never be emitted,
    # whatever a poisoned class recommends. (The adapters path already sends the ceiling via output_budget; _autotune
    # mutates the cap on the raw SDK-patch path that bypasses it, so it carries its own copy of the same law.)
    from ... import adapters as _ad, pricing
    try:
        _pub = int(pricing.max_output_tokens(model) or 0)
    except Exception:
        _pub = 0
    _send_floor = min(int(_ad.TOKEN_FLOOR), _pub) if _pub else int(_ad.TOKEN_FLOOR)
    if mode == "apply" and cap < _send_floor:
        kw[_tok_key] = cap = _send_floor                   # a sub-floor cap truncates for no saving — raise it, always
        _fkey = (sig, "floor")
        if _fkey not in _autotune_said:
            _autotune_said.add(_fkey)
            print(f"[spend_gate] AUTOTUNE {_tok_key} → {_send_floor} for '{intent or model}' — a cap below the "
                  f"{_send_floor}-token output floor truncates for no saving (billed on tokens GENERATED; a higher "
                  f"cap is free, only a too-low one cuts the answer)", file=sys.stderr)
        _log({"kind": "autotune", "direction": "floor", "sig": sig, "model": model,
              "intent": intent or None, "to": _send_floor})

    # RAISE — the money direction. Evidence is a cap at or below what the class demonstrably produces, or
    # any truncation at all. Truncated samples are censored out of the percentiles (they measure the cap,
    # not the work) but they are exactly the signal that the cap is too small, so they COUNT toward whether
    # we know enough to act. A cap can never be raised past what the provider will emit.
    if cut > 0 or (p95 and cap < p95):
        if complete + cut < AUTOTUNE_MIN_OBS:
            return
        # The SAME authority chain the metered path uses — the SHARED resolver, so this SDK-patch path can no longer
        # DRIFT from _call_guarded. It previously did published→catalog only, OMITTING the learned-fact tier, so a
        # model known only via a healed fact was clamped to the absolute backstop and a poisoned recommend could be
        # raised OVER its real ceiling → the same 400 _call_guarded avoids. output_ceiling folds in the learned tier
        # AND the backstop, so `ceiling` is always the real per-model cap (or MAX_TOKEN_CEILING when nothing knows it).
        _MAX_ABS = int(_ad.MAX_TOKEN_CEILING)
        try:
            ceiling = int(pricing.output_ceiling(_ad.provider_for(model), model, _MAX_ABS))
        except Exception as _ce:
            from ... import config as _cfg
            _cfg.warn_once(f"autotune: could not resolve an output ceiling for {model!r} ({str(_ce)[:60]}) — "
                           f"capping the raise at the absolute {_MAX_ABS:,} backstop, not the recommend.")
            ceiling = _MAX_ABS
        # Never raise past the per-model ceiling (or, when unknown, the absolute MAX_TOKEN_CEILING backstop the
        # resolver already returned) — so a poisoned recommend can never go out over-cap (fail-safe, not a no-op).
        target = min(rec, ceiling)
        if target <= cap:
            return
        key = (sig, "raise")
        if mode == "apply":
            kw[_tok_key] = target                              # the model's OWN cap key (never hardcoded max_tokens)
        if key not in _autotune_said:
            _autotune_said.add(key)
            verb = "AUTOTUNE" if mode == "apply" else "AUTOTUNE (suggest)"
            print(f"[spend_gate] {verb} {_tok_key} {cap} → {target} for '{intent or model}' — this class "
                  f"TRUNCATED {cut}/{complete + cut} time(s); a cut-off answer is 100% waste, you were "
                  f"billed for the input and a body that does not parse"
                  + ("" if mode == "apply" else " (set gate.autotune=apply to act)"), file=sys.stderr)
        if mode == "apply":
            _log({"kind": "autotune", "direction": "raise", "sig": sig, "model": model,
                  "intent": intent or None, "from": cap, "to": target, "n_obs": complete + cut,
                  "n_truncated": cut, "p99": b.get("p99"), "ceiling": ceiling})
        return

    # SHRINK — costs nothing either way (billing is on tokens generated), so it may only pull an OVER-LARGE cap down
    # to the floor, NEVER below it: shrink to max(measured recommend, the 32K output floor). A cap already at or below
    # the floor is never shrunk. Keeps the conservative vetoes (clean history + enough observations).
    _shrink_to = max(rec, _send_floor)
    if complete < AUTOTUNE_MIN_OBS or cut > 0 or cap <= _shrink_to * AUTOTUNE_SLACK:
        return
    key = (sig, mode)
    if mode == "apply":
        kw[_tok_key] = _shrink_to                             # the model's OWN cap key (never hardcoded max_tokens)
        _log({"kind": "autotune", "direction": "shrink", "sig": sig, "model": model,
              "intent": intent or None, "from": cap, "to": _shrink_to, "n_obs": complete, "p99": b.get("p99")})
        if key not in _autotune_said:
            _autotune_said.add(key)
            print(f"[spend_gate] AUTOTUNE {_tok_key} {cap} → {_shrink_to} for '{intent or model}' "
                  f"(measured p99 {b.get('p99')}, n={complete}, 0 truncations, floored at {_send_floor} — sharpens "
                  f"the worst-case estimate without dropping below the output floor; saves no money, since you are "
                  f"billed on tokens GENERATED — kw autotune=False to opt out)", file=sys.stderr)
    elif key not in _autotune_said:
        _autotune_said.add(key)
        print(f"[spend_gate] autotune(suggest): {_tok_key} {cap} vs measured p99×1.5 = {rec} for "
              f"'{intent or model}' (n={b['n']}) — gate.autotune=apply clamps this automatically",
              file=sys.stderr)


def _handle_unpriced_estimate(error, *, surface, model=None, batch=False):
    if _refuse_metered_active():
        raise MeteredCallRefused(f"metered call refused (refuse_metered active): {surface} {model}") from error
    intent = _call_corpus_accessors.resolve_calls_current().get("intent") or ""
    if not _allow() and _calls_cap_applies(intent, include_budget=True):
        raise SpendGateRefused(f"Cap cannot be enforced for unpriced {surface} {model or ''}: {error}") from error
    print(f"[spend_gate] WARN {surface} {model or ''}: cost is NOT captured; {error}. "
          "Set a unit price with a source using `spendguard price` or `spendguard sync-prices`.", file=sys.stderr)


def _handle_unruled_image(error, *, batch=False):
    limit = _cap() if batch else _rt_budget()
    intent = _call_corpus_accessors.resolve_calls_current().get("intent") or ""
    if math.isfinite(limit) or _calls_cap_applies(intent, include_budget=True):
        raise SpendGateRefused(f"Cap cannot be enforced: image token estimate is UNRULED: {error}") from error
    print(f"[spend_gate] WARN image token estimate is UNRULED; cost cannot be estimated: {error}", file=sys.stderr)


class RealtimeEstimateUnavailable(SpendGateRefused):
    """The request's realtime cost could not be estimated or checked."""


def _refuse_realtime_estimate_failure(error):
    """Record and refuse an uncheckable cost unless explicitly forced."""
    cause = f"{type(error).__name__}: {error}"
    forced = os.getenv("GATE_FORCE") == "1"
    _log({"kind": "realtime", "decision": "estimate_unavailable_override" if forced else
          "estimate_unavailable_refused", "cause": cause})
    if not forced:
        raise RealtimeEstimateUnavailable(f"realtime estimate unavailable: {cause}") from error
    print(f"[spend_gate] WARN realtime estimate unavailable ({cause}); forced override", file=sys.stderr)


def _rt_precheck_guard(est_fn, kw):
    """Fail closed on request-cost estimation and cap errors; autotune and usage injection are best effort.

    No infrastructure exception is exempted from the cost decision: SQLite busy/locked is allowed only
    during accepted-batch recording. Post-call accounting remains independently fail-open.
    """
    if _refuse_metered_active():
        raise MeteredCallRefused("metered call refused (refuse_metered active)")
    try:
        try:
            _autotune(kw, (est_fn(kw) or (None,))[0])
        except Exception:
            pass  # autotune is optional; the estimator is evaluated again for the cost decision
        m, i, o = est_fn(kw)
        for tool in kw.get("tools") or ():
            if isinstance(tool, dict) and tool.get("type") in ("web_search", "web_search_preview", "web_search_20250305"):
                _refuse_unknown_unit_price("web_search_call", m)
        _rt_precheck(None, m, i, o)
    except deliberate_stop_types():
        raise
    except pricing.PriceUnknownError as error:
        _handle_unpriced_estimate(error, surface="realtime", model=kw.get("model"))
        return
    except Exception as error:
        _refuse_realtime_estimate_failure(error)
        return
    try:
        _inject_usage(kw, est_fn)
    except deliberate_stop_types():
        raise
    except Exception as error:
        print(f"[spend_gate] WARN realtime usage injection error ({error}); allowing", file=sys.stderr)


def _account_failopen(r, model, kw, est_fn, act_fn, t0, is_async):
    """POST-call: record usage, FAIL-OPEN. Returns exactly what the caller must receive — a transparent stream proxy
    for streams (yields the same chunks), else `r` UNCHANGED. NEVER raises and NEVER substitutes a different value,
    so accounting can fail any way it likes without altering or breaking the call's result."""
    try:
        if kw.get("stream"):                                  # capture actual usage as the stream is consumed
            try:
                return _observe_stream(r, model, kw, est_fn, t0, is_async,
                                       account_error=lambda error: account_provider_error_usage(error, model, kw))
            except Exception:
                _rt_account(model, kw, r, est_fn, act_fn, time.monotonic() - t0)   # proxy build failed → estimate, keep r
                return r
        _rt_account(model, kw, r, est_fn, act_fn, time.monotonic() - t0)
        return r
    except Exception as e:
        print(f"[spend_gate] WARN realtime accounting failed ({e}); call unaffected", file=sys.stderr)
        return r


def _wrap_gated(orig, is_async, pre=None, post=None):
    """The ONE spend-gate method wrapper — the shared structure every gated SDK method uses: check the kill-switch,
    run the real call (sync or async), and time it. Each surface supplies only its own two hooks, so _gate_wrap /
    _wrap_rt / _wrap_rt_units cannot drift on that structure (there is one copy of it):
      pre(self, a, kw)       — pre-call. Each hook owns its error and refusal policy.
      post(kw, r, t0) -> r   — post-call accounting; returns the (possibly-adjusted) result and never raises.
    Either hook may be None. _disabled() (the kill-switch) is re-checked before each hook, exactly as the three
    hand-written wrappers did. Invariants pinned by tests/test_gate_properties.py + tests/test_gate_consolidation.py."""
    if is_async:
        @functools.wraps(orig)
        async def w(self, *a, **kw):
            if pre is not None and not _disabled():
                pre(self, a, kw)
            t0 = time.monotonic()
            r = await _call_orig_async(orig, self, a, kw)
            if post is not None and not _disabled():
                r = post(kw, r, t0)
            return r
    else:
        @functools.wraps(orig)
        def w(self, *a, **kw):
            if pre is not None and not _disabled():
                pre(self, a, kw)
            t0 = time.monotonic()
            r = _call_orig(orig, self, a, kw)
            if post is not None and not _disabled():
                r = post(kw, r, t0)
            return r
    w._spend_gated = True
    return w


def _scoped_gate_orig(orig, is_async, scoped):
    if scoped is None:
        return orig
    from .billed_ceiling_door import scoped_sdk_call_wrapper, scoped_unsupported_sdk_wrapper
    if scoped is False:
        return scoped_unsupported_sdk_wrapper(orig, is_async)
    return scoped_sdk_call_wrapper(orig, scoped, is_async)


def _deferred_scoped_gate_orig(orig, is_async, scoped):
    if is_async:
        @functools.wraps(orig)
        async def deferred_async(*args, **kwargs):
            return await _scoped_gate_orig(orig, is_async, scoped)(*args, **kwargs)
        return deferred_async

    @functools.wraps(orig)
    def deferred_sync(*args, **kwargs):
        return _scoped_gate_orig(orig, is_async, scoped)(*args, **kwargs)
    return deferred_sync


def _wrap_rt(orig, est_fn, act_fn, is_async):
    # Two fail-open halves around the real call: pre-check (only deliberate enforcement may block) and post-account
    # (never raises, never alters the result). The user's LLM call must be untouched by any gate bug. See
    # tests/test_gate_properties.py for the invariants this upholds. Structure shared via _wrap_gated.
    return _wrap_gated(
        _deferred_scoped_gate_orig(orig, is_async, act_fn), is_async,
        pre=lambda self, a, kw: _rt_precheck_guard(est_fn, kw),
        post=lambda kw, r, t0: _account_failopen(r, kw.get("model"), kw, est_fn, act_fn, t0, is_async),
    )


realtime_by_day = _admission_accessors.resolve_realtime_by_day


class _GatedMessageStream:
    """Proxy around anthropic's MessageStream that records the call once the final message exists.

    Everything is delegated except `get_final_message`, which is where the provider's own usage numbers
    first become available. Attribute delegation keeps `text_stream`, iteration and the rest untouched —
    a proxy that broke normal streaming would be worse than the leak it closes."""

    def __init__(self, inner, owner, final_attr):
        self._inner, self._owner, self._final_attr = inner, owner, final_attr

    def __getattr__(self, name):
        # Only the final-result getter is intercepted; text_stream, iteration, until_done, close and the
        # rest pass straight through. A proxy that changed normal streaming would be a worse bug than the
        # leak it closes. The getter differs by SDK — anthropic get_final_message, openai
        # get_final_completion — so it is a parameter rather than a hardcoded method name.
        inner = getattr(self._inner, name)
        if name != self._final_attr:
            return inner

        def _recording(*a, **kw):
            res = inner(*a, **kw)
            self._owner.record(res)
            return res
        return _recording

    def __iter__(self):
        return iter(self._inner)


class _GatedStreamManager:
    """Wraps `Messages.stream(...)`'s context manager so a streamed call reaches the ledger.

    THE LEAK THIS CLOSES. RT_INTERCEPTORS patched `Messages.create` only, and `adapters._call_once` calls
    `messages.stream(...)` for EVERY Anthropic request ("STREAM, always" — the SDK refuses a non-streaming
    request whose max_tokens implies a long run). `stream` is a different method on the same class, so it
    was never patched: the call went out, the provider billed it, and no charge row was ever written.

    Measured 2026-08-12: a call through adapters cost $0.000030 and produced gate_calls +1, charges +0,
    while the identical request through `messages.create` produced charges +1. On 2026-08-12 the gate saw
    3,585 calls and recorded 19 Anthropic charges. In a tool whose purpose is proving the ledger matches
    the bill, its own primary path for its primary provider was invisible — and under-capture reads as
    thrift, so nothing looked wrong.

    Recording happens on get_final_message() because that is when the provider's usage is known, and it is
    idempotent: a caller that asks twice is billed once."""

    def __init__(self, inner, model, kw, t0, final_attr, est_fn, act_fn):
        self._inner, self._model, self._kw, self._t0 = inner, model, kw, t0
        self._final_attr, self._est_fn, self._act_fn = final_attr, est_fn, act_fn
        self._recorded = False
        self._entered_stream = None

    def record(self, msg):
        if self._recorded or msg is None:
            return
        self._recorded = True
        try:
            _rt_account(self._model, self._kw, msg, self._est_fn, self._act_fn,
                        latency=time.monotonic() - self._t0)
        except Exception as e:                       # capture must never break the caller's call
            sys.stderr.write(f"[spend_gate] WARN streamed anthropic call not recorded ({e}) — "
                             f"this call is MISSING from the ledger.\n")

    def __enter__(self):
        try:
            self._entered_stream = self._inner.__enter__()
        except Exception as error:
            _account_sdk_error(error, self._kw)
            raise
        return _GatedMessageStream(self._entered_stream, self, self._final_attr)

    def __exit__(self, *exc):
        interrupted = bool(exc and exc[0] is not None)
        try:
            if interrupted and _account_sdk_error(exc[1], self._kw):
                self._recorded = True
            if interrupted and not self._recorded and self._entered_stream is not None:
                # The SDK accumulates provider-reported usage before a failed read; do not resume that read.
                snapshot = getattr(self._entered_stream, "current_message_snapshot", None)
                usage = self._act_fn(snapshot) if snapshot is not None else None
                if usage:
                    self._recorded = True
                    provider_usage = getattr(snapshot, "usage", None)
                    _record_rt(self._model, self._kw, *usage, cached=_cached_in(snapshot),
                               cache_creation=_cache_creation(snapshot),
                               cache_read_tok=getattr(provider_usage, "cache_read_input_tokens", None),
                               latency=time.monotonic() - self._t0, partial_usage=True)
            # LAST CHANCE. A caller that consumed the stream without calling get_final_message would
            # otherwise slip through; the SDK has already accumulated the message by exit, so this costs
            # nothing and closes the path. Silent on failure — never mask the caller's own exception.
            if not interrupted and not self._recorded:
                inner = getattr(self._inner, "__stream__", None) or getattr(self._inner, "_stream", None)
                getter = getattr(inner, self._final_attr, None) if inner is not None else None
                if callable(getter):
                    self.record(getter())
        except Exception as error:
            if interrupted:
                sys.stderr.write(f"[spend_gate] WARN interrupted stream usage not recorded ({error})\n")
        return self._inner.__exit__(*exc)


class _GatedAsyncMessageStream:
    """Async twin of _GatedMessageStream. The final-result getter is a coroutine, so it is awaited and the
    recording happens on its result."""

    def __init__(self, inner, owner, final_attr):
        self._inner, self._owner, self._final_attr = inner, owner, final_attr

    def __getattr__(self, name):
        inner = getattr(self._inner, name)
        if name != self._final_attr:
            return inner

        async def _recording(*a, **kw):
            res = await inner(*a, **kw)
            self._owner.record(res)
            return res
        return _recording

    def __aiter__(self):
        return self._inner.__aiter__()


class _GatedAsyncStreamManager:
    """Async streaming helpers spend exactly like the sync ones, and were exactly as unclaimed.

    Found by the surface-coverage guard immediately after the sync hole was closed — which is the point of
    a guard that enumerates the SDK rather than trusting a hand-written list: the sync fix would otherwise
    have looked complete."""

    def __init__(self, inner, model, kw, t0, final_attr, est_fn, act_fn):
        self._inner, self._model, self._kw, self._t0 = inner, model, kw, t0
        self._final_attr, self._est_fn, self._act_fn = final_attr, est_fn, act_fn
        self._recorded = False

    def record(self, msg):
        if self._recorded or msg is None:
            return
        self._recorded = True
        try:
            _rt_account(self._model, self._kw, msg, self._est_fn, self._act_fn,
                        latency=time.monotonic() - self._t0)
        except Exception as e:
            sys.stderr.write(f"[spend_gate] WARN streamed async call not recorded ({e}) — MISSING from "
                             f"the ledger.\n")

    async def __aenter__(self):
        try:
            return _GatedAsyncMessageStream(await self._inner.__aenter__(), self, self._final_attr)
        except Exception as error:
            _account_sdk_error(error, self._kw)
            raise

    async def __aexit__(self, *exc):
        if exc and exc[1] is not None:
            _account_sdk_error(exc[1], self._kw)
        return await self._inner.__aexit__(*exc)


# OpenAI's `.stream()` helpers build `partial(self.create, ...)` — they call the ALREADY-GATED create(stream=True)
# internally, and create(stream=True) records the call (measured: exactly one ledger row, via _observe_stream on
# its Stream result). So the `.stream()` surface is COVERED by create; adding a recorder here double-counts
# (measured: Responses.stream wrote two identical rows). Anthropic's `.stream()` instead hits self._post directly
# (the 2,921-call leak), bypassing create, so it genuinely needs its own recorder (get_final_message).
# _STREAM_PASSTHROUGH marks the create-delegating kind: set _spend_gated (so the SDK-surface sweep is satisfied)
# and return the SDK manager UNCHANGED — the inner gated create does the accounting, exactly once.
_STREAM_PASSTHROUGH = "passthrough:inner-create-records"


def _wrap_async_stream(orig, final_attr, est_fn, act_fn):
    @functools.wraps(orig)
    def stream(self, *a, **kw):
        from .billed_ceiling_door import scoped_sdk_stream_reservation, wrap_billed_stream_manager
        reservation = None
        if final_attr != _STREAM_PASSTHROUGH:
            if not _disabled():
                _rt_precheck_guard(est_fn, kw)
            reservation = scoped_sdk_stream_reservation(self, a, kw)
        mgr = orig(self, *a, **kw)                    # NOT awaited: .stream() returns the manager directly
        if final_attr == _STREAM_PASSTHROUGH:
            return mgr                                # inner gated create records; a recorder here would double-count
        t0 = time.monotonic()
        try:
            gated = _GatedAsyncStreamManager(mgr, kw.get("model") or (a[0] if a else "?"), kw, t0,
                                             final_attr, est_fn, act_fn)
            return wrap_billed_stream_manager(gated, reservation, final_attr, act_fn)
        except SpendGateRefused:
            raise                                     # never fail-open on a deliberate stop
        except Exception as e:                        # LOUD fail-open: a wrapper bug must not break the caller's
            print(f"[spend_gate] WARN could not gate a streamed async call ({type(e).__name__}: {e}) — this "
                  f"stream is UNRECORDED", file=sys.stderr)   # call, but the dropped accounting must be VISIBLE
            return mgr
    stream._spend_gated = True
    return stream


def _wrap_stream(orig, final_attr, est_fn, act_fn):
    @functools.wraps(orig)
    def stream(self, *a, **kw):
        from .billed_ceiling_door import scoped_sdk_stream_reservation, wrap_billed_stream_manager
        reservation = None
        if final_attr != _STREAM_PASSTHROUGH:
            if not _disabled():
                _rt_precheck_guard(est_fn, kw)
            reservation = scoped_sdk_stream_reservation(self, a, kw)
        mgr = orig(self, *a, **kw)
        if final_attr == _STREAM_PASSTHROUGH:
            return mgr                                # inner gated create records; a recorder here would double-count
        t0 = time.monotonic()
        try:
            gated = _GatedStreamManager(mgr, kw.get("model") or (a[0] if a else "?"), kw, t0,
                                        final_attr, est_fn, act_fn)
            return wrap_billed_stream_manager(gated, reservation, final_attr, act_fn)
        except SpendGateRefused:
            raise                                     # never fail-open on a deliberate stop
        except Exception as e:                        # LOUD fail-open: an un-proxied stream beats a broken call,
            print(f"[spend_gate] WARN could not gate a streamed call ({type(e).__name__}: {e}) — this stream is "
                  f"UNRECORDED", file=sys.stderr)      # but the dropped accounting must be VISIBLE, never silent
            return mgr
    stream._spend_gated = True
    return stream


# The SDK streaming HELPERS — separate methods from `create`. Two kinds, and the distinction is load-bearing:
#   • ANTHROPIC `.stream()` hits self._post DIRECTLY, bypassing create — the 2,921-call leak. The manager
#     (records on get_final_message) is the SOLE recorder. Regular + beta, sync + async.
#   • OPENAI `.stream()` builds partial(self.create, …) → it calls the ALREADY-GATED create(stream=True), which
#     records the call. So it is COVERED by create; a recorder here would DOUBLE-COUNT (measured). Mark it
#     _STREAM_PASSTHROUGH: gated for the surface sweep, manager delegated unchanged, accounting via the inner create.
STREAM_INTERCEPTORS = [
    ("anthropic.resources.messages", "Messages", "stream", "get_final_message", _est_anth_msg, _act_anth_msg),
    ("anthropic.resources.messages", "AsyncMessages", "stream", "get_final_message",
     _est_anth_msg, _act_anth_msg, True),
    ("anthropic.resources.beta.messages", "Messages", "stream", "get_final_message", _est_anth_msg, _act_anth_msg),
    ("anthropic.resources.beta.messages", "AsyncMessages", "stream", "get_final_message",
     _est_anth_msg, _act_anth_msg, True),
    # OpenAI: create-delegating → PASSTHROUGH (inner gated create records; est/act unused on this path).
    ("openai.resources.chat.completions", "Completions", "stream", _STREAM_PASSTHROUGH, None, None),
    ("openai.resources.chat.completions", "AsyncCompletions", "stream", _STREAM_PASSTHROUGH, None, None, True),
    ("openai.resources.responses", "Responses", "stream", _STREAM_PASSTHROUGH, None, None),
    ("openai.resources.responses", "AsyncResponses", "stream", _STREAM_PASSTHROUGH, None, None, True),
]


def _patch_method(module_path, class_name, method, make_wrapped, *, optional=False):
    """The ONE 'gate one SDK method' primitive: resolve module.Class.method, skip it when it is already gated
    (idempotent) or — for an optional surface — absent, else replace it with make_wrapped(current). Every _apply*
    is a thin caller that supplies only HOW to build the wrapper, so the resolve + idempotency + patch mechanics
    cannot drift across the four surfaces (batch / realtime / unit-priced / streaming). Pinned by
    tests/test_gate_consolidation.py."""
    import importlib
    cls = getattr(importlib.import_module(module_path), class_name)
    cur = getattr(cls, method, None) if optional else getattr(cls, method)
    if cur is None or getattr(cur, "_spend_gated", False):
        return
    setattr(cls, method, make_wrapped(cur))


def _apply_stream(module_path, class_name, method, final_attr, est_fn, act_fn, is_async=False):
    """Patch an SDK streaming helper (optional=True: the surface may be absent on older SDKs). Builds a stream
    wrapper — separate from _apply_rt because these return a context manager, so usage is not available at return."""
    wrap = _wrap_async_stream if is_async else _wrap_stream
    _patch_method(module_path, class_name, method,
                  lambda cur: wrap(cur, final_attr, est_fn, act_fn), optional=True)


RT_INTERCEPTORS = [
    # (module, class, method, est_fn, act_fn, is_async)
    ("openai.resources.chat.completions", "Completions", "create", _est_oai_chat, _act_oai_chat, False),
    ("openai.resources.chat.completions", "AsyncCompletions", "create", _est_oai_chat, _act_oai_chat, True),
    ("openai.resources.responses", "Responses", "create", _est_oai_resp, _act_oai_resp, False),
    ("openai.resources.responses", "AsyncResponses", "create", _est_oai_resp, _act_oai_resp, True),
    ("anthropic.resources.messages", "Messages", "create", _est_anth_msg, _act_anth_msg, False),
    ("anthropic.resources.messages", "AsyncMessages", "create", _est_anth_msg, _act_anth_msg, True),
    ("openai.resources.embeddings", "Embeddings", "create", _est_oai_embeddings, _act_oai_embeddings, False),
    ("openai.resources.embeddings", "AsyncEmbeddings", "create", _est_oai_embeddings, _act_oai_embeddings, True),
    # STRUCTURED-OUTPUT helpers (`.parse`) — a SEPARATE self._post spend path beside `create`, one no table
    # named (found by the SDK-surface seam sweep). Chat parse carries chat usage; Responses parse carries
    # Responses usage — so each mirrors its own `create` entry's est/act.
    ("openai.resources.chat.completions", "Completions", "parse", _est_oai_chat, _act_oai_chat, False),
    ("openai.resources.chat.completions", "AsyncCompletions", "parse", _est_oai_chat, _act_oai_chat, True),
    ("openai.resources.responses", "Responses", "parse", _est_oai_resp, _act_oai_resp, False),
    ("openai.resources.responses", "AsyncResponses", "parse", _est_oai_resp, _act_oai_resp, True),
    # Anthropic ALSO has a structured-output `.parse` (self._post, takes messages+max_tokens) — surfaced by the
    # dynamic sweep, not the original spec; same usage shape as Messages.create, so same est/act.
    ("anthropic.resources.messages", "Messages", "parse", _est_anth_msg, _act_anth_msg, False),
    ("anthropic.resources.messages", "AsyncMessages", "parse", _est_anth_msg, _act_anth_msg, True),
    # Anthropic BETA messages (anthropic.resources.beta.messages) — the beta twin of the entire Messages surface,
    # a separate self._post spend path the dynamic sweep flagged (create + parse; stream is in STREAM_INTERCEPTORS).
    # Same usage shape as non-beta → same est/act.
    ("anthropic.resources.beta.messages", "Messages", "create", _est_anth_msg, _act_anth_msg, False),
    ("anthropic.resources.beta.messages", "AsyncMessages", "create", _est_anth_msg, _act_anth_msg, True),
    ("anthropic.resources.beta.messages", "Messages", "parse", _est_anth_msg, _act_anth_msg, False),
    ("anthropic.resources.beta.messages", "AsyncMessages", "parse", _est_anth_msg, _act_anth_msg, True),
    # LEGACY text completions (`client.completions.create`) — the pre-chat endpoint, still a live self._post
    # spend path; usage is prompt/completion tokens (→ _act_oai_chat), input is `prompt` (→ _est_oai_legacy).
    ("openai.resources.completions", "Completions", "create", _est_oai_legacy, _act_oai_chat, False),
    ("openai.resources.completions", "AsyncCompletions", "create", _est_oai_legacy, _act_oai_chat, True),
]


# ── UNIT surfaces (non-token billing: images / transcription / TTS / fine-tune jobs) ──────────────
# est_usd_fn(kw) → (model, est_usd) for the $-direct precheck; act_fn(kw, result) does its OWN
# recording (each surface's actuals live in a different place). Unpriced units → the call is still
# recorded as unpriced with a loud per-model warning — unknown cost is never a $0 charge.
_unit_warned = set()


def _warn_unpriced_unit(kind, model):
    if (kind, model) not in _unit_warned:
        _unit_warned.add((kind, model))
        print(f"[spend_gate] WARN no {kind} unit price for '{model}' — cost is NOT captured "
              f"(add prices.json unit_prices.{kind} with a source, or `spendguard sync-prices`)", file=sys.stderr)


def _est_usd_images(kw):
    model = kw.get("model") or ""
    n = int(kw.get("n") or 1)
    variant = f"{kw.get('size') or ''}:{kw.get('quality') or ''}".strip(":")
    try:
        return model, n * pricing.unit_price("image", model, variant or None)
    except KeyError:
        # WARN in the ESTIMATE path too, not just the actuals. This value feeds the PRE-SPEND cap check, so an
        # unpriced image model estimated at $0 can never trip a cap — and the user only learned about it after
        # the money was gone. For a pre-spend gate that is exactly backwards.
        _warn_unpriced_unit("image", model)
        return model, 0.0


_act_images = functools.partial(
    _admission_accessors.resolve__act_images,
    record_rt=lambda *a, **k: _record_rt(*a, **k),
)


def _est_usd_transcription(kw):
    return kw.get("model") or "", 0.0                # duration unknown pre-call — actuals carry the $


_act_transcription = functools.partial(
    _admission_accessors.resolve__act_transcription,
    record_rt=lambda *a, **k: _record_rt(*a, **k),
)


def _est_usd_speech(kw):
    model = kw.get("model") or ""
    chars = len(kw.get("input") or "")
    try:
        return model, chars * pricing.unit_price("tts_char", model)
    except KeyError:
        _warn_unpriced_unit("tts_char", model)       # pre-spend path must be loud too — see _est_usd_images
        return model, 0.0


_act_speech = functools.partial(
    _admission_accessors.resolve__act_speech,
    record_rt=lambda *a, **k: _record_rt(*a, **k),
)


def _est_usd_finetune(kw):
    return kw.get("model") or "", 0.0                # training tokens unknown until the job runs


_act_finetune = _admission_accessors.resolve__act_finetune


def _wrap_rt_units(orig, est_usd_fn, act_fn, is_async):
    # Unit-priced surfaces fail closed on pre-call estimates; accounting retains its separate fail-open path.
    def _unit_pre(self, a, kw):
        try:
            m, usd = est_usd_fn(kw)
            if est_usd_fn is _est_usd_images:
                variant = f"{kw.get('size') or ''}:{kw.get('quality') or ''}".strip(":")
                _refuse_unknown_unit_price("image", m, variant or None)
            elif est_usd_fn is _est_usd_speech:
                _refuse_unknown_unit_price("tts_char", m)
            elif est_usd_fn is _est_usd_transcription:
                _refuse_unknown_unit_price("audio_second", m)
            _rt_precheck_usd(None, m, usd)
        except deliberate_stop_types():
            raise
        except Exception as error:
            _refuse_realtime_estimate_failure(error)


    def _unit_post(kw, r, t0):
        try:
            act_fn(kw, r)
        except Exception as e:
            print(f"[spend_gate] WARN unit accounting failed ({e}); call unaffected", file=sys.stderr)
        return r
    return _wrap_gated(_deferred_scoped_gate_orig(orig, is_async, False), is_async, pre=_unit_pre, post=_unit_post)


def _apply_units(module_path, class_name, method, est_usd_fn, act_fn, is_async):
    _patch_method(module_path, class_name, method,
                  lambda cur: _wrap_rt_units(cur, est_usd_fn, act_fn, is_async))


UNIT_INTERCEPTORS = [
    ("openai.resources.images", "Images", "generate", _est_usd_images, _act_images, False),
    ("openai.resources.images", "AsyncImages", "generate", _est_usd_images, _act_images, True),
    ("openai.resources.audio.transcriptions", "Transcriptions", "create", _est_usd_transcription, _act_transcription, False),
    ("openai.resources.audio.transcriptions", "AsyncTranscriptions", "create", _est_usd_transcription, _act_transcription, True),
    ("openai.resources.audio.speech", "Speech", "create", _est_usd_speech, _act_speech, False),
    ("openai.resources.audio.speech", "AsyncSpeech", "create", _est_usd_speech, _act_speech, True),
    ("openai.resources.fine_tuning.jobs", "Jobs", "create", _est_usd_finetune, _act_finetune, False),
    ("openai.resources.fine_tuning.jobs", "AsyncJobs", "create", _est_usd_finetune, _act_finetune, True),
]


def _gate_openai_batch_create(kw, args=()):
    """Marker for the file-backed batch admission wrapper."""


def _openai_batch_ledger():
    from . import budget
    return budget._ledger()


def _openai_batch_file_check(file_id, data):
    ledger = _openai_batch_ledger()
    context = contextvars.copy_context()
    def admit_external_openai_batch_file(est):
        return ledger.admit_openai_batch_file(
            file_id, est["cost"], lambda: context.run(_decide_and_account, est))
    return _gate_openai_files({"purpose": "batch", "file": io.BytesIO(data)}, admission=admit_external_openai_batch_file)


def _openai_batch_error(file_id, error):
    def fail(_kw, _args):
        raise ValueError(f"file {file_id}: {error}") from error
    return _guard(fail, {}, (), cost_estimate=True,
                  force=bool(_call_corpus_accessors.resolve_calls_current().get("batch_force")))


def _openai_batch_post(gate_fn, kw, result, admitted):
    if gate_fn is _gate_openai_files:
        if admitted is not None:
            est, booking_id = admitted
            _openai_batch_ledger().record_openai_batch_file(result.id, booking_id, est["cost"])
    elif admitted:
        _openai_batch_ledger().link_openai_batch_file(kw["input_file_id"], result.id)
    return result


def _wrap_openai_batch_surface(orig, gate_fn, is_async):
    scoped = _deferred_scoped_gate_orig(orig, is_async, False)
    async def async_wrapped(self, *args, **kw):
        admitted = None
        if not _disabled():
            if gate_fn is _gate_openai_files:
                admitted = _guard(gate_fn, kw, args, cost_estimate=True)
            else:
                file_id = kw["input_file_id"]
                try:
                    admitted = _openai_batch_ledger().lookup_openai_batch_file(file_id)
                    if admitted is None:
                        response = await self._client.files.content(file_id)
                        data = response.read()
                        import inspect
                        if inspect.isawaitable(data):
                            data = await data
                        admitted = _openai_batch_file_check(file_id, data)
                except deliberate_stop_types():
                    raise
                except Exception as error:
                    _openai_batch_error(file_id, error)
        result = await _call_orig_async(scoped, self, args, kw)
        return _openai_batch_post(gate_fn, kw, result, admitted) if not _disabled() else result

    def sync_wrapped(self, *args, **kw):
        admitted = None
        if not _disabled():
            if gate_fn is _gate_openai_files:
                admitted = _guard(gate_fn, kw, args, cost_estimate=True)
            else:
                file_id = kw["input_file_id"]
                try:
                    admitted = _openai_batch_ledger().lookup_openai_batch_file(file_id)
                    if admitted is None:
                        admitted = _openai_batch_file_check(file_id, self._client.files.content(file_id).read())
                except deliberate_stop_types():
                    raise
                except Exception as error:
                    _openai_batch_error(file_id, error)
        result = _call_orig(scoped, self, args, kw)
        return _openai_batch_post(gate_fn, kw, result, admitted) if not _disabled() else result
    wrapped = functools.wraps(orig)(async_wrapped if is_async else sync_wrapped)
    wrapped._spend_gated = True
    return wrapped


# ── Interceptor registry — adding a provider/surface = one entry + a gate_fn ──
# Each entry: (module_path, class_name, method, gate_fn(kw, args), is_async)
# gate_fn estimates from the call's kwargs/args and calls _decide() (which may raise
# SpendGateRefused to block). To add a future SDK: write its gate_fn, then either append
# here or call register(...) — no other code changes.
INTERCEPTORS = [
    ("openai.resources.files", "Files", "create", _gate_openai_files, False),
    ("openai.resources.files", "AsyncFiles", "create", _gate_openai_files, True),
    ("openai.resources.batches", "Batches", "create", _gate_openai_batch_create, False),
    ("openai.resources.batches", "AsyncBatches", "create", _gate_openai_batch_create, True),
    ("anthropic.resources.messages.batches", "Batches", "create", _gate_anthropic, False),
    ("anthropic.resources.messages.batches", "AsyncBatches", "create", _gate_anthropic, True),
]
_EXTRA = []


def register(module_path: str, class_name: str, method: str, gate_fn, is_async: bool = False,
             *, cost_estimate: bool = False) -> None:
    """Register an SDK callback; mark cost-estimating callbacks to fail closed on errors."""
    _EXTRA.append((module_path, class_name, method, gate_fn, is_async, cost_estimate))


def _guard(gate_fn, kw, a, *, cost_estimate=False, force=False):
    """Refuse failed batch cost checks and record the cause or explicit force override.

    Non-cost third-party callbacks retain fail-open behavior. Only SQLite busy/locked errors from
    accepted-batch recording are allowed by that recording operation, never from a cost check.
    Deliberate stops always propagate.
    """
    from spendguard.generate.execution import UnsupportedBatchEndpoint

    try:
        return gate_fn(kw, a)
    except deliberate_stop_types():
        raise
    except UnsupportedBatchEndpoint as error:
        raise SpendGateRefused(f"Cannot enforce batch cap: {error}") from error
    except Exception as e:
        if not (cost_estimate or gate_fn in (_gate_openai_files, _gate_anthropic)):
            print(f"[spend_gate] WARN non-cost gate error ({e}); allowing (fail-open)", file=sys.stderr)
            return
        cause = f"{type(e).__name__}: {e}"
        forced = force or os.getenv("GATE_FORCE") == "1"
        _log({"decision": "estimate_unavailable_override" if forced else "estimate_unavailable_refused",
              "cause": cause})
        if not forced:
            raise BatchEstimateUnavailable(f"batch estimate unavailable: {cause}") from e
        print(f"[spend_gate] WARN estimate unavailable ({cause}); forced override", file=sys.stderr)


def _gate_wrap(orig, gate_fn, is_async, cost_estimate=False):
    # Batch surfaces: a single pre-call guard, no post-call accounting.
    # Structure shared via _wrap_gated.
    if gate_fn in (_gate_openai_files, _gate_openai_batch_create):
        return _wrap_openai_batch_surface(orig, gate_fn, is_async)
    return _wrap_gated(_deferred_scoped_gate_orig(orig, is_async, False), is_async,
                       pre=lambda self, a, kw: _guard(gate_fn, kw, a, cost_estimate=cost_estimate))


def _apply(module_path, class_name, method, gate_fn, is_async, cost_estimate=False):
    _patch_method(module_path, class_name, method, lambda cur: _gate_wrap(cur, gate_fn, is_async, cost_estimate))


def _apply_rt(module_path, class_name, method, est_fn, act_fn, is_async):
    _patch_method(module_path, class_name, method, lambda cur: _wrap_rt(cur, est_fn, act_fn, is_async))


class _GatePackagePostImportLoader:
    """Run callbacks inside the package import lock, before import can return a usable SDK."""

    def __init__(self, loader, finder, package):
        self.loader, self.finder, self.package = loader, finder, package

    def create_module(self, spec):
        create = getattr(self.loader, "create_module", None)
        return create(spec) if create is not None else None

    def exec_module(self, module):
        if self.loader is not None:
            execute = getattr(self.loader, "exec_module", None)
            if execute is not None:
                execute(module)
            else:
                module = self.loader.load_module(module.__name__)
        # A failed/interrupted callback aborts import and stays registered for a retry.
        try:
            self.finder.finish_package_import(module)
        except BaseException:
            package_module_prefix = f"{self.package}."
            for imported_module_name in tuple(sys.modules):
                if imported_module_name == self.package or imported_module_name.startswith(package_module_prefix):
                    sys.modules.pop(imported_module_name, None)
            raise

    def __getattr__(self, name):
        return getattr(self.loader, name)


class _GatePackagePostImportFinder:
    """One-shot top-package callbacks; delegation preserves other importers' precedence."""

    def __init__(self):
        self.callbacks = {}
        self.package_locks = {}
        self.active_packages = set()
        self.lock = _threading.RLock()

    def find_spec(self, fullname, path=None, target=None):
        with self.lock:
            if fullname not in self.callbacks:
                return None
        for finder in tuple(sys.meta_path):
            if finder is self:
                continue
            find_spec = getattr(finder, "find_spec", None)
            if find_spec is not None:
                spec = find_spec(fullname, path, target)
            else:
                import importlib.util
                loader = finder.find_module(fullname, path)
                spec = importlib.util.spec_from_loader(fullname, loader) if loader is not None else None
            if spec is not None:
                spec.loader = _GatePackagePostImportLoader(spec.loader, self, fullname)
                return spec
        return None

    def register_package_callback(self, package, callback):
        """Own registry mutation explicitly; callbacks survive failed imports until successful completion."""
        import importlib
        with self.lock:
            callbacks = self.callbacks.setdefault(package, [])
            if callback not in callbacks:
                callbacks.append(callback)
            if self not in sys.meta_path:
                sys.meta_path.insert(0, self)
        module = sys.modules.get(package)
        if module is None:
            return
        spec = getattr(module, "__spec__", None)
        if getattr(spec, "_initializing", False) and isinstance(spec.loader, _GatePackagePostImportLoader):
            return  # The importing thread owns completion; never wait while its caller may own a release event.
        module = importlib.import_module(package)
        if getattr(getattr(module, "__spec__", None), "_initializing", False):
            raise SpendGateRefused("Cannot arm an SDK whose unwrapped import is executing in this thread")
        self.finish_package_import(module)

    def finish_package_import(self, module):
        package = module.__name__
        with self.lock:
            package_lock = self.package_locks.setdefault(package, _threading.RLock())
        with package_lock:
            if package in self.active_packages:
                return
            self.active_packages.add(package)
            try:
                with self.lock:
                    callbacks = tuple(self.callbacks.get(package, ()))
                for callback in callbacks:
                    callback(module)
                    with self.lock:
                        self.callbacks[package].remove(callback)
                with self.lock:
                    if not self.callbacks.get(package):
                        self.callbacks.pop(package, None)
                    if not self.callbacks and self in sys.meta_path:
                        sys.meta_path.remove(self)
            finally:
                self.active_packages.remove(package)


_gate_package_import_finder = _GatePackagePostImportFinder()

_ADAPTER_GATED_SDK_MODULES = {
    "litellm": ("litellm_adapter", "litellm_adapter_is_wired", "set_litellm_realtime_recorder"),
    "google.generativeai": ("vertex_adapter", "vertex_adapter_is_wired", "set_vertex_realtime_recorder"),
    "google.genai": ("vertex_adapter", "vertex_adapter_is_wired", "set_vertex_realtime_recorder"),
    "vertexai": ("vertex_adapter", "vertex_adapter_is_wired", "set_vertex_realtime_recorder"),
}


def _register_gate_package_postimport(package, callback):
    """Patch an existing package now, or its first successful import before it becomes reachable.

    Never hold the registry lock while importing: another thread can own the package import lock.
    import_module also waits for an already-running package import to finish before applying callbacks.
    """
    _gate_package_import_finder.register_package_callback(package, callback)


def _patch_sdk_package_surfaces(package):
    """Apply the historical per-entry policy, scoped to the package whose import just finished."""
    for spec in INTERCEPTORS + _EXTRA:
        if spec[0].partition(".")[0] != package:
            continue
        try:
            _apply(*spec)
        except ModuleNotFoundError:
            pass  # that SDK isn't installed in this env — silently skip
        except Exception as e:
            print(f"[spend_gate] WARN patch {spec[0]}.{spec[1]}.{spec[2]} skipped: {e}", file=sys.stderr)
    for spec in RT_INTERCEPTORS:               # real-time accounting + cumulative budget
        if spec[0].partition(".")[0] != package:
            continue
        try:
            _apply_rt(*spec)
        except ModuleNotFoundError:
            pass
        except Exception as e:
            print(f"[spend_gate] WARN rt-patch {spec[0]}.{spec[1]}.{spec[2]} skipped: {e}", file=sys.stderr)
    for spec in STREAM_INTERCEPTORS:           # SDK streaming HELPERS (a different method from `create`)
        if spec[0].partition(".")[0] != package:
            continue
        try:
            _apply_stream(*spec)
        except ModuleNotFoundError:
            pass
        except Exception as e:
            print(f"[spend_gate] WARN stream patch {spec[0]}.{spec[1]}.{spec[2]} skipped: {e} — STREAMED "
                  f"CALLS ON THAT SURFACE WILL NOT BE RECORDED.", file=sys.stderr)
    for spec in UNIT_INTERCEPTORS:             # non-token billing (images / transcription / TTS / ft jobs)
        if spec[0].partition(".")[0] != package:
            continue
        try:
            _apply_units(*spec)
        except ModuleNotFoundError:
            pass
        except Exception as e:
            print(f"[spend_gate] WARN unit-patch {spec[0]}.{spec[1]}.{spec[2]} skipped: {e}", file=sys.stderr)


def _patch_imported_sdk_package(module):
    _patch_sdk_package_surfaces(module.__name__)


def _install_imported_adapter_sdk(module):
    """Wire the adapter selected for an SDK whose import has just completed."""
    import importlib
    adapter_module_name, _verifier_name, recorder_setter_name = _ADAPTER_GATED_SDK_MODULES[module.__name__]
    adapter_module = importlib.import_module("..." + adapter_module_name, __package__)
    getattr(adapter_module, recorder_setter_name)(_record_rt)
    if not adapter_module.install(force=False):
        print(f"[spend_gate] WARN adapter {adapter_module_name} did not wire imported SDK {module.__name__}",
              file=sys.stderr)


def _imported_adapter_sdk_is_wired(module_name):
    """Use each adapter's real capture signal; an imported-but-unwired SDK is never covered."""
    import importlib
    adapter_module_name, verifier_name, _recorder_setter_name = _ADAPTER_GATED_SDK_MODULES[module_name]
    adapter_module = importlib.import_module("..." + adapter_module_name, __package__)
    return bool(getattr(adapter_module, verifier_name)())


_gate_registration_lock = threading.Lock()
_gate_registration_attempted = False
_gate_registration_owner = None


def _reset_gate_registration_after_fork():
    """A forked interpreter needs its own registration and an unlocked lock."""
    global _gate_registration_lock, _gate_registration_attempted, _gate_registration_owner
    _gate_registration_lock = threading.Lock()
    _gate_registration_attempted = False
    _gate_registration_owner = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_gate_registration_after_fork)


def _register_installing_enforcing_interpreter() -> bool:
    """Collect our diagnostics explicitly while leaving host process streams untouched.

    Third-party code invoked during registration, such as a distribution finder,
    retains its normal access to the host's streams.
    """
    registration_stderr = io.StringIO()
    enforcing_fleet = None
    registration_exception = None
    try:
        from spendguard.platform import platform_accessors as enforcing_fleet
        registration_result = enforcing_fleet.resolve_register_enforcing_interpreter(diagnostic_stream=registration_stderr)
    except Exception as exc:
        registration_exception = exc
        registration_result = False
    captured_stderr = registration_stderr.getvalue()
    if enforcing_fleet is not None and (registration_exception is not None or captured_stderr.strip()):
        try:
            enforcing_fleet.resolve_record_enforcing_interpreter_registration_failure(
                exception=registration_exception, captured_stderr=captured_stderr)
        except Exception:
            pass
    return registration_result is True


def _register_interpreter_once_with_reentry_guard():
    """Claim bookkeeping once without waiting for foreign registration code."""
    global _gate_registration_attempted, _gate_registration_owner
    owner = object()
    try:
        with _gate_registration_lock:
            if _gate_registration_attempted or _gate_registration_owner is not None:
                return
            _gate_registration_owner = owner
        succeeded = _register_installing_enforcing_interpreter()
        with _gate_registration_lock:
            _gate_registration_attempted = succeeded
    finally:
        with _gate_registration_lock:
            if _gate_registration_owner is owner:
                _gate_registration_owner = None


def install(cap: "float | None" = None, *, register_interpreter=True) -> None:
    """Arm absent SDKs and idempotently patch imported ones; preserve fail-open per-entry warnings."""
    if cap is not None:
        os.environ["GATE_CAP"] = str(cap)
    for package in core_gated_sdk_packages():
        _register_gate_package_postimport(package, _patch_imported_sdk_package)
    for module_name in _ADAPTER_GATED_SDK_MODULES:
        try:
            _register_gate_package_postimport(module_name, _install_imported_adapter_sdk)
        except Exception as e:
            print(f"[spend_gate] WARN adapter import hook for {module_name} skipped: {e}", file=sys.stderr)
    import importlib
    adapter_recorder_setters = {
        adapter_module_name: recorder_setter_name
        for adapter_module_name, _verifier_name, recorder_setter_name in _ADAPTER_GATED_SDK_MODULES.values()
    }
    for _mod in ("litellm_adapter", "bedrock_adapter", "vertex_adapter"):
        try:                                    # provider breadth (LiteLLM / direct Bedrock / direct Vertex) — wire
            _adapter_module = importlib.import_module("..." + _mod, __package__)
            recorder_setter_name = adapter_recorder_setters.get(_mod)
            if recorder_setter_name is not None:
                getattr(_adapter_module, recorder_setter_name)(_record_rt)
            _adapter_module.install(force=False)   # only if the underlying SDK is
        except Exception as e:                   # ALREADY imported; never force-import a heavy optional dep at startup.
            print(f"[spend_gate] WARN adapter {_mod} startup wiring skipped: {e}", file=sys.stderr)
    try:                                         # third-party providers: `pip install spendguard-provider-X` is all a
        from ... import provider_plugins           # user does — entry points activate here, fail-open per plugin
        provider_plugins.load_plugins()                  # (recipe: docs/PROVIDERS.md; conformance: spendguard.provider_kit)
    except Exception as e:
        print(f"[spend_gate] WARN provider plugins skipped: {e}", file=sys.stderr)
    try:                                         # raw-HTTP visibility net (capture-first, never blocks) — SDK-originated
        from ... import http_capture               # traffic is suppressed via the _call_orig ContextVar (no double count)
        http_capture.install()
        global arm_billed_ceiling_transports
        arm_billed_ceiling_transports = http_capture.arm_billed_ceiling_transports
        _admission_accessors.set_arm_billed_ceiling_transports_resolver(arm_billed_ceiling_transports)
    except Exception as e:
        print(f"[spend_gate] WARN raw-HTTP capture skipped: {e}", file=sys.stderr)
    if register_interpreter:
        _register_interpreter_once_with_reentry_guard()


def _any_patched():
    """True iff at least one SDK surface is actually gated in THIS interpreter (enforcement is live here)."""
    for spec in INTERCEPTORS + _EXTRA + RT_INTERCEPTORS + UNIT_INTERCEPTORS:
        module_path, class_name, method = spec[0], spec[1], spec[2]
        try:
            cls = getattr(sys.modules.get(module_path), class_name)
            if getattr(getattr(cls, method, None), "_spend_gated", False):
                return True
        except Exception:
            continue
    return False


def gated_sdk_modules():
    """Importable module names whose PRESENCE means 'an LLM SDK spendguard can gate is installed here' — the set
    the REQUIRE fail-closed probe checks for the 'installed yet not patched' state. Derived from the static
    interceptor specs (so it can't drift from what the gate actually patches: today openai/anthropic) PLUS the
    optional adapters' SDKs, which register dynamically only AFTER their SDK imports — so the probe must name
    them itself to fire before that. Deliberately EXCLUDES boto3 (bedrock): a general AWS SDK whose mere presence
    does not imply LLM use, and which only gates after an explicit install_bedrock()."""
    mods = {spec[0].split(".")[0]
            for spec in INTERCEPTORS + _EXTRA + RT_INTERCEPTORS + UNIT_INTERCEPTORS + STREAM_INTERCEPTORS}
    mods.update(_ADAPTER_GATED_SDK_MODULES)
    return sorted(mods)


def core_gated_sdk_packages():
    """Top-level SDK packages covered by the gate's static interceptor surfaces."""
    specs = INTERCEPTORS + _EXTRA + RT_INTERCEPTORS + STREAM_INTERCEPTORS + UNIT_INTERCEPTORS
    return sorted({spec[0].partition(".")[0] for spec in specs})


def _unarmed_sdk_details():
    """Each installed core SDK must be fully patched or covered by a live import-completion hook.

    Optional adapters must have their exact live callback armed before import, or their real capture signal after
    import. Importability failures are indeterminate, never evidence that a provider is absent. No SDK is imported.
    """
    import importlib.util
    specs = INTERCEPTORS + _EXTRA + RT_INTERCEPTORS + STREAM_INTERCEPTORS + UNIT_INTERCEPTORS
    packages = set(core_gated_sdk_packages())
    finder = _gate_package_import_finder
    unarmed_details = []
    for module_name in gated_sdk_modules():
        package = module_name.partition(".")[0]
        try:
            if package not in sys.modules and importlib.util.find_spec(package) is None:
                continue
            if module_name not in sys.modules and importlib.util.find_spec(module_name) is None:
                continue
        except Exception as import_error:
            unarmed_details.append(f"{module_name}: importability check failed ({import_error})")
            continue
        if module_name in _ADAPTER_GATED_SDK_MODULES:
            with finder.lock:
                armed = (finder in sys.meta_path
                         and _install_imported_adapter_sdk in finder.callbacks.get(module_name, ()))
            adapter_module = sys.modules.get(module_name)
            if adapter_module is None:
                if not armed:
                    unarmed_details.append(f"{module_name}: live import hook missing")
                continue
            adapter_spec = getattr(adapter_module, "__spec__", None)
            if getattr(adapter_spec, "_initializing", False):
                if not armed or not isinstance(adapter_spec.loader, _GatePackagePostImportLoader):
                    unarmed_details.append(f"{module_name}: import completion hook missing")
                continue
            try:
                if not _imported_adapter_sdk_is_wired(module_name):
                    unarmed_details.append(f"{module_name}: adapter capture callback missing")
            except Exception as adapter_error:
                unarmed_details.append(f"{module_name}: adapter capture check failed ({adapter_error})")
            continue
        with finder.lock:
            armed = finder in sys.meta_path and _patch_imported_sdk_package in finder.callbacks.get(package, ())
        module = sys.modules.get(package)
        if module is None:
            if not armed:
                unarmed_details.append(f"{module_name}: live import hook missing")
            continue
        module_spec = getattr(module, "__spec__", None)
        if getattr(module_spec, "_initializing", False):
            if not armed or not isinstance(module_spec.loader, _GatePackagePostImportLoader):
                unarmed_details.append(f"{module_name}: import completion hook missing")
            continue
        found_surface = False
        for spec in specs:
            if spec[0].partition(".")[0] != package:
                continue
            cls = getattr(sys.modules.get(spec[0]), spec[1], None)
            method = getattr(cls, spec[2], None)
            if method is not None:
                found_surface = True
                if not getattr(method, "_spend_gated", False):
                    unarmed_details.append(f"{spec[0]}.{spec[1]}.{spec[2]}: interceptor missing")
        if not found_surface:
            unarmed_details.append(f"{module_name}: no intercepted SDK surface found")
    return unarmed_details


def _enforcement_armed():
    """Whether every installed SDK is intercepted or covered by a live import-completion hook."""
    return not _unarmed_sdk_details()


def require(cap: "float | None" = None) -> None:
    """FAIL-CLOSED guard — ensure the gate is actually ENFORCING in this interpreter, else raise. Put at the
    top of any script that must not spend ungated; it refuses to run if spendguard was bypassed or disabled:

        import spendguard; spendguard.require()      # then your client.batches.create(...) / chat calls

    This is the fix for the #1 bypass: running under a python/venv where the gate never auto-installed."""
    if _disabled():
        raise SpendGateRefused("spendguard is DISABLED (GATE_DISABLE / `spendguard off`) but this script "
                               "called require() — refusing to spend ungated. `spendguard on` to re-enable.")
    install(cap=cap)
    if not _enforcement_armed():
        unarmed_description = "; ".join(_unarmed_sdk_details()) or "SDK enforcement could not be verified"
        raise SpendGateRefused(
            "spendguard is NOT enforcing in this interpreter — an installed LLM SDK is neither fully patched "
            f"nor covered by a live import hook: {unarmed_description}. require() refuses to spend ungated. "
            "Fix: run under a gated venv (`spendguard doctor` must report ENFORCING HERE: YES), "
            "or import spendguard before the named SDK is imported/used.")


def _render_key_status_lines(statuses, down):
    """The doctor's per-provider KEY + LIVENESS lines, as strings — PURE, so it is testable without running the CLI
    (the render loop used to inline this, mixing liveness inference into printing). `statuses` =
    config.provider_key_status(); `down` = {provider: {reason,fix,...}} of METERED providers whose RAW KEY the last
    health check could NOT verify (reliability.health_reds, kind=metered — sweep pings the raw metered API with
    metered_only, so a 'down' metered row means the KEY failed to authenticate, never merely 'the provider was
    unreachable via some lane route'). A resolved key that is in `down` renders 🟡 'resolved but NOT verified' —
    'resolved' (the key STRING is present) is NOT 'valid' (it authenticates), the split that let a rotated, 401ing key
    read all-green. Any OTHER down metered provider (gemini / zai / kimi …) gets its own liveness line, so a failed
    key is visible per-provider, not only in the footer."""
    from ... import config
    lines, shown = [], set()
    for st in statuses:
        prov = st["prov"]
        shown.add(prov)
        if st["state"] == "missing":
            lines.append(f"  key {prov:<9}: 🔴 MISSING — reconcile/report will see NO {prov} spend (add it to {config.KEYS_ENV})")
        elif st["state"] == "shadowed":
            lines.append(f"  key {prov:<9}: 🟡 resolved …{st['resolved4']} — SHADOWED: an external env/.env value overrides "
                         f"keys.env (…{st['declared4']}). A stale shadow is how a ROTATED key keeps 401ing. Remove it, or "
                         f"declare a per-repo key as {st['name']}__<profile> in keys.env (+ key_profile in .spendguard.json).")
        elif prov in down:                             # RESOLVED (string present) is not VALID (authenticates)
            d = down[prov]
            r = str(d.get("reason") or "").strip()
            note = (f": {r[:90]}" if r else "") + (("; " + d["fix"]) if d.get("fix") else "")
            lines.append(f"  key {prov:<9}: 🟡 resolved …{st['resolved4']} (from {st['source']}) but NOT verified — the "
                         f"raw metered key FAILED the last health check{note}. `spendguard health --run` re-checks it.")
        else:
            lines.append(f"  key {prov:<9}: 🟢 resolved …{st['resolved4']} (from {st['source']})")
    for prov, d in down.items():                       # gemini / zai / kimi etc. the cache saw DOWN, surfaced per-provider
        if prov in shown:
            continue
        r = str(d.get("reason") or "").strip()
        note = (f": {r[:90]}" if r else "") + (("; " + d["fix"]) if d.get("fix") else "")
        lines.append(f"  key {prov:<9}: 🟡 raw metered key NOT verified by the last health check{note}. `spendguard health --run` re-checks it.")
    return lines


def _editable_install_record_paths():
    """Return distinct RECORD-owned installation paths for this interpreter."""
    from spendguard.platform.platform_accessors import installed_interpreter_distribution_records
    return [path for path, _ in installed_interpreter_distribution_records()]


def _stale_editable_install():
    """(stale, code_v, meta_v) — is this a STALE EDITABLE INSTALL? True when the RUNNING code's version (`_version`
    SSOT, read live from source) != this venv's INSTALL-time metadata (importlib.metadata, frozen at `pip install -e`
    time). The drift matters because the frozen DEP SET is also stale: any dependency a newer version added is NOT
    installed here, so a lazy import fails at runtime (the 'reviewer unavailable' / ImportError class the caller hit).
    meta_v is None when metadata is unreadable — that is 'unknown', NOT a skew (we never flag on a failed read)."""
    try:
        from spendguard.platform._version import __version__ as code_v
    except Exception:
        return False, None, None
    from spendguard.platform.platform_accessors import installed_interpreter_distribution_records
    records = installed_interpreter_distribution_records()
    meta_v = records[0][1] if records else None
    return bool(len(records) > 1 or (meta_v and meta_v != code_v)), code_v, meta_v


def validate_advisor():
    """Both advisor models MUST be priced in pricing.py (else the meta estimate/cap can't be computed).
    Returns a list of human-readable problems (empty = OK). Lives here beside its sole caller
    (control_gate_runtime's doctor advisor check), not in store.configuration: the pricing coupling belongs
    at the admission layer that consumes it, keeping config free of a reference_data (pricing) import."""
    from ... import config
    problems = []
    for role, m in (("advisor.model", config.advisor_model()), ("advisor.judge_model", config.advisor_judge_model())):
        try:
            pricing.price(m)
        except Exception as e:
            problems.append(f"{role}={m!r}: {e}")
    return problems


# Escape hatch read only by control_gate_runtime's doctor path; co-located with its sole user so that
# the module's import-site line pins (architectural dynamic-import ratchet) stay stable above this point.
ALLOW_UNPRICED_ADVISOR_ENV = "SPENDGUARD_ALLOW_UNPRICED_ADVISOR"


def _report_doctor_consumer_registry_audit(_code_v):
    """Report fleet installation drift and return whether it binds doctor."""
    _consumer_install_drift_found = False
    try:
        from spendguard.platform import platform_accessors as _platform_accessors
        _consumer_drift = _platform_accessors.resolve_consumer_install_drift(include_pinned=True)
        _consumer_install_drift_found = any(not _drift.get("pin_converged") for _drift in _consumer_drift)
        for _drift in _consumer_drift:
            if _drift.get("pin_converged"):
                print(f"  fleet consumer: pinned {_drift.get('venv')} at version {_drift['pinned_version']}")
                continue
            if _drift.get("pinned_version") or (_drift.get("error") and not _drift.get("remediation")):
                print(f"  fleet consumer: 🔴 {_drift.get('venv')} — {_drift.get('error')}")
                continue
            _skew = (f"running source v{_code_v}, install pinned v{_drift.get('metadata_version')}"
                     if _drift.get("metadata_version") else _drift.get("error", "install state unknown"))
            print(f"  fleet consumer (registered, may differ from this interpreter): 🔴 {_drift.get('venv')} — {_skew}; "
                  f"fix: `{_drift.get('remediation')}`")
        _registry_audit = _platform_accessors.resolve_reconcile_registered_host_installations()
        for _escape in _registry_audit["escapes"]:
            _consumer_install_drift_found = True
            print(f"  registry  : 🔴 REGISTRATION ESCAPE {_escape.get('python_executable')} "
                  f"(discovered via {_escape.get('source')}); fix: `{_escape.get('remediation')}`")
        for _registry_gap in _registry_audit.get("gaps", ()):
            # Clear but non-blocking: an unverifiable inventory source (e.g. pipx not installed) is a
            # named gap we surface honestly, but a small/benign unavailability must not stop work by
            # binding doctor's exit. Only a genuine registration drift (an escape, above) binds.
            print(f"  registry  : 🔴 UNVERIFIABLE {_registry_gap.get('source')} inventory — "
                  f"{_registry_gap.get('reason')}")
        if _registry_audit["complete"]:
            print(f"  registry  : 🟢 complete across {len(_registry_audit['discovered'])} "
                  "discovered host installation(s)")
    except Exception as _consumer_audit_error:
        print(f"  consumer  : ? install audit failed: {_consumer_audit_error}")
    return _consumer_install_drift_found


def _report_doctor_pending_user_site_restores():
    """Report unreviewed rollback journals without mutating the user site."""
    try:
        from spendguard.platform import platform_accessors as _platform_accessors
        rows = _platform_accessors.resolve_review_distribution_pending_restores(resume=False)
        for row in rows:
            print(f"  user-site : 🔴 UNREVIEWED — {row['surface']}: {row['straggler_reason']}")
        return bool(rows)
    except Exception as error:
        print(f"  user-site : 🔴 UNREVIEWED — restoration audit unavailable: {error}")
        return True


def _report_doctor_eval_judge_policy():
    """Report the required eval judge using recorded lane state only."""
    from datetime import datetime, timezone
    from . import bulkgate
    if not bulkgate.require_eval():
        return
    from spendguard import lane_balance
    try:
        judge, basis = lane_balance.resolve_lane_gate_judge(read_only=True)
        lane, state, timestamp, candidates, recorded = lane_balance.recorded_lane_gate_judge_state(
            judge, include_details=True)
        age = "age unavailable"
        if timestamp:
            try:
                observed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                age = f"{max(0, int((datetime.now(timezone.utc) - observed).total_seconds()))}s ago"
            except (AttributeError, TypeError, ValueError):
                pass
        if state is True:
            kind = "ok"
            label = "READY"
        elif state is False:
            kind = "failure"
            label = (f"NOT READY: last check failed at {timestamp}" + (" (stale)" if not recorded.get("fresh") else "")
                     if age != "age unavailable" else "NOT READY: failure, time unknown")
            if recorded.get("reason"):
                label += f": {recorded['reason']}"
        elif timestamp and recorded.get("status") is True and not recorded.get("fresh"):
            kind = "failure"
            label = f"NOT READY: last success at {timestamp} is stale"
        elif timestamp or recorded.get("recorded"):
            kind = "failure"
            label = "NOT READY: malformed recorded state"
        else:
            kind = "warning"
            label = "eval judge readiness not checked yet; run spendguard lanes --probe"
        marker = "🟢" if kind == "ok" else "🟡" if kind == "warning" else "🔴"
        detail = f"  {marker} eval judge {judge} ({basis}), lane {lane or 'none'}: {label} ({age})"
        if state is not True:
            detail += (f"; recorded READY candidates: {lane_balance.format_recorded_judge_candidates(candidates)}; "
                       "pin with --eval-model or gate.eval_model")
        print(detail)
        return {"kind": kind, "source": "eval judge", "reason": detail.strip()}
    except Exception as exc:
        detail = f"require_eval on, eval judge NOT READY: recorded state unavailable: {exc}"
        print(f"  🔴 {detail}")
        return {"kind": "failure", "source": "eval judge", "reason": detail}



def _doctor_leak_refresh_hint(stale_label, refresh_missing):
    return refresh_missing['detail'] if stale_label and refresh_missing else '`spendguard doctor --live` refreshes'


def _doctor_cached_ledger_coverage(cline):
    if cline and "% accounted" in cline:
        return cline.replace("% accounted", "% dollar coverage of priced batches") + " (cached coverage period may be unspecified)"
    return cline


def _print_cached_batch_completeness(ledger_sync):
    try:
        print("  " + ledger_sync.render_batch_completeness_status(ledger_sync.cached_batch_verdict()))
    except Exception as verdict_error:
        print(f"  batch completeness: not evaluated — check failed ({verdict_error})")


def _print_doctor_executor_pool_health(settlement_backlog):
    """Show the exit-coordinator pool record that settlement_backlog_health carries:
    a named degradation when the pool factory fell back to the standard executor, and
    any pools cut off at the shared exit grace with their per-call terminal counts."""
    exit_pools = settlement_backlog.get("executor_pools") or {}
    if exit_pools.get("degraded"):
        print(f"  executor pools: 🔴 DEGRADED — {exit_pools['degraded_reason']}")
    if exit_pools.get("pools_cut_off"):
        print(f"  executor pools: {exit_pools['pools_cut_off']} pool(s) cut off at the exit grace, "
              f"{exit_pools['calls_abandoned']} call(s) still cut off (this process)")
    if exit_pools.get("calls_finished_after_cutoff"):
        print(f"  executor pools: {exit_pools['calls_finished_after_cutoff']} cut-off call(s) later finished "
              "and were recorded as finished (this process)")


def _print_served_model_vendor_check_notice(pending):
    count = sum(len(models) for models in pending.values())
    if count:
        print(f"  catalog   : {count} served models need vendor check; `spendguard check-prices` lists them")


def control_gate_runtime(cmd: str = "status", live: bool = False):
    """Render gate status and return the diagnostic contract.

    ``doctor`` returns nonzero when an install-integrity invariant is violated,
    the active advisor cap cannot be priced, or required eval-judge readiness is
    failed or unreviewed. A startup-gate gap means this process is armed but bare
    ``python`` would not auto-load the gate. A
    process that is simply not armed here (``ENFORCING HERE: NO`` on an otherwise
    healthy install, e.g. ``doctor`` run from an ungated shell) is REPORTED loudly
    but does not bind the exit code — you must be able to diagnose from anywhere.
    Reported UNKNOWN catalogue or headroom coverage likewise does not change the
    exit status. Other control commands retain their existing success contract.
    """
    _stale_install = False              # metadata lag is advisory; deploy aligns the active install
    _consumer_install_drift_found = False
    _doctor_startup_gate_gap_found = False
    _advisor_unpriced_cap_binds = False
    _doctor_causes = [{"kind": "ok", "source": "doctor", "reason": "diagnostics completed"}]
    if cmd == "off":
        open(FLAG, "w").write("disabled\n")
        print(f"🔴 spend gate DISABLED (persistent). Re-enable: spendguard on\n  flag: {FLAG}")
    elif cmd == "on":
        if os.path.exists(FLAG):
            os.remove(FLAG)
        print("🟢 spend gate ENABLED.")
    else:  # status / doctor
        print(f"spend gate: {'🔴 DISABLED' if _disabled() else '🟢 ENABLED'}   (cap ${_cap():.0f})")
        print(f"  python    : {sys.executable}")
        from ... import config
        _doctor_budget_backend = config.budget_backend()
        if _doctor_budget_backend == "sqlite":
            print(f"  budget enforcement: durable, cross-process (budget_backend={_doctor_budget_backend})")
        else:
            print(f"  budget enforcement: process-local, NON-DURABLE (budget_backend={_doctor_budget_backend}); "
                  "cross-process cap + durable spend-events require budget_backend=sqlite")
        # version of the CODE running (SSOT) vs THIS venv's install-time metadata: an editable install freezes its
        # dist-info version at install time, so a stale one silently under-reports (it read 0.7.2 while running
        # 0.10.0 code). Surface the drift here so a stale editable install is visible, not silent.
        _stale_install, _code_v, _meta_v = _stale_editable_install()
        if _stale_install:
            _duplicate_records = _editable_install_record_paths()
            if len(_duplicate_records) > 1:
                print(f"  version   : 🟡 duplicate install records: {', '.join(_duplicate_records)}; "
                      "run `spendguard deploy` to align the active editable install.")
            else:
                print(f"  version   : 🟡 {_code_v} (running code) ≠ {_meta_v} (install metadata) — "
                      "editable metadata lags source. Dependencies may also need refresh; run `spendguard deploy` "
                      "to align the active editable install.")
        elif _code_v:
            print(f"  version   : 🟢 {_code_v}")
        if cmd == "doctor":
            from spendguard.store.spend_search import print_lane_failure_visibility
            print_lane_failure_visibility(indent="  ")
            from .intent_family_visibility import print_doctor_intent_family_budgets
            print_doctor_intent_family_budgets()
            _consumer_install_drift_found = _report_doctor_consumer_registry_audit(_code_v)
            _consumer_install_drift_found |= _report_doctor_pending_user_site_restores()
        install(register_interpreter=cmd != "doctor")
        enforcing = _enforcement_armed()
        startup_gate_active = True
        if cmd == "doctor":
            from spendguard.platform import platform_accessors as _platform_accessors
            startup_gate_active = _platform_accessors.resolve__startup_gate_active(sys.executable)
            _doctor_startup_gate_gap_found = enforcing and not startup_gate_active
        if _doctor_startup_gate_gap_found:
            print(f"  {ENFORCING_MARKER}: 🔴 {ENFORCING_NO} — this process is armed, but startup does NOT "
                  "auto-load the gate — scripts run via bare `python` here are NOT governed")
            _hidden_gate_pth = _platform_accessors.resolve_gate_pth_hidden_diagnosis(sys.executable)
            if _hidden_gate_pth:
                print(f"    diagnosis: installed {_hidden_gate_pth['path'].name} carries macOS UF_HIDDEN, "
                      "so CPython site.addpackage silently skips it at startup.")
                if _hidden_gate_pth["under_fileprovider"]:
                    print("    iCloud Drive FileProvider metadata causes its daemon to re-apply the hidden bit.")
                print("    fix: move this venv out of the iCloud/FileProvider tree (for example, recreate or "
                      "move it under `~/.venvs/<project>` and symlink the project's `.venv` back); the flag "
                      "is re-asserted in place, and `.nosync` does NOT exclude the directory from FileProvider.")
            else:
                print("    fix: install the startup hook with `spendguard install-hook --venv <v>` / `--user`, "
                      "then rerun `spendguard doctor` from that interpreter.")
        else:
            print(f"  {ENFORCING_MARKER}: "
                  f"{'🟢 ' + ENFORCING_YES + ' — calls from this interpreter are gated' if enforcing else '🔴 ' + ENFORCING_NO + ' — calls from THIS interpreter are NOT gated (bypass!)'}")
        if not enforcing and not _doctor_startup_gate_gap_found:
            print("    fix: run under a gated venv, `spendguard install-hook --venv <v>` / `--user`, "
                  "or `import spendguard; spendguard.require()` at the top of the script.")
        try:
            from spendguard.platform import platform_accessors as _platform_accessors
            _registration_status = _platform_accessors.resolve_enforcing_interpreter_registration_status()
            if _registration_status["registered"] is True:
                print("  registry  : 🟢 enforcing interpreter registered for fleet management")
            else:
                print(f"  registry  : 🔴 enforcing-but-UNREGISTERED — {_registration_status['error'] or 'not registered'}; "
                      "register with `spendguard install-hook --venv <v>` / `--user`")
                _consumer_install_drift_found = True
        except Exception as _registration_status_error:
            print(f"  registry  : 🔴 enforcing-but-UNREGISTERED — status unavailable: "
                  f"{_registration_status_error}")
            _consumer_install_drift_found = True
        try:
            from . import bulkgate
            _bm = bulkgate.mode()
            print(f"  ENFORCING bulk test+estimate: {'🟢 ' + _bm.upper() if _bm != 'off' else '🔴 OFF'}"
                  f"  (>{bulkgate.preview_max()} reqs needs fresh estimate+test; SPENDGUARD_ENFORCE=off|warn|block)")
        except Exception:
            pass
        try:                                          # DEAD bandit-list entries — a name matching NO recorded intent
            from ... import lane_balance                #   protects/selects nothing (axis-4: absence read as success)
            for _lk, _cov in (lane_balance.bandit_list_coverage() or {}).items():
                if not _cov.get("read_ok"):           # a ledger read failure is not 'all fine' AND not 'all unmatched'
                    print(f"  ? advisor.{_lk}: could not check entries (calls ledger unreadable) — not 'all fine'")
                    continue
                _un = _cov.get("unmatched") or []
                if not _un:
                    print(f"  🟢 advisor.{_lk}: all {len(_cov.get('entries') or [])} entries match a recorded intent")
                    continue
                _src = _cov.get("sources") or {}          # who REGISTERED each pin (register_critical) — attributed, not a typo
                _suspect = [e for e in _un if e not in _src]      # no owner → the real 'typo / stale / verify' case
                _registered = [e for e in _un if e in _src]       # a consumer PINNED it — benign, just not run here yet
                if _suspect:
                    print(f"  🟡 advisor.{_lk}: {len(_suspect)} UNREGISTERED entr{'y' if len(_suspect) == 1 else 'ies'} "
                          f"match NO recorded intent — {', '.join(_suspect)}  (a typo, a stale name, or an intent not yet run — verify)")
                if _registered:
                    _by = {}
                    for _e in _registered:
                        _by.setdefault(_src[_e], []).append(_e)
                    _who = '; '.join(f"{len(_v)} by {_k}" for _k, _v in sorted(_by.items()))
                    print(f"  🟢 advisor.{_lk}: {len(_registered)} registered pin(s) not run here yet ({_who}) — expected, protected on first use")
        except Exception:
            pass
        # AN UNPRICED ADVISOR MODEL IS A BROKEN CAP, and config.validate_advisor() has said so since it was
        # written — to nobody, because nothing called it. If either advisor model is missing from pricing.py
        # the meta ESTIMATE cannot be computed, so the meta cap has nothing to compare against and the
        # estimate-first discipline silently degrades to "run it and find out". doctor is where a user goes
        # to ask whether this machine is configured correctly, so it is where the answer belongs.
        try:
            _probs = validate_advisor()
            print(f"  advisor   : {'🟢 both models priced' if not _probs else '🔴 UNPRICED — the meta cap cannot be computed'}")
            for _p in _probs:
                print(f"      {_p}")
                print("      fix: spendguard price <model> --in <$/1M> --out <$/1M> --source '<url>'")
            if _probs:
                from ... import adapters as _adapters
                _advisor_is_active_default = _adapters._default_reasoning_is_best_value()
                _unpriced_advisor_roles = ", ".join(_problem.split("=", 1)[0] for _problem in _probs)
                if _advisor_is_active_default:
                    print(f"      magnitude: {len(_probs)} unpriced advisor role(s) ({_unpriced_advisor_roles}); "
                          "advisor.default_reasoning=best-value → meta-calls flow uncapped NOW")
                    if os.getenv(ALLOW_UNPRICED_ADVISOR_ENV) == "1":
                        print(f"      bind waived by {ALLOW_UNPRICED_ADVISOR_ENV}=1; UNPRICED remains unresolved")
                    else:
                        _advisor_unpriced_cap_binds = True
                        print(f"      doctor will exit non-zero; set {ALLOW_UNPRICED_ADVISOR_ENV}=1 to proceed anyway")
                else:
                    print(f"      magnitude: {len(_probs)} unpriced advisor role(s) ({_unpriced_advisor_roles}); "
                          "advisor is opt-in / not the default → no meta-calls currently uncapped — latent")
        except Exception as _e:
            print(f"  advisor   : ? could not be checked ({type(_e).__name__}) — not the same as 'fine'")
        print(f"  flag file : {FLAG}  ({'present → off' if os.path.exists(FLAG) else 'absent'})")
        print(f"  env       : GATE_DISABLE={os.getenv('GATE_DISABLE','')!r}  GATE_ALLOW={os.getenv('GATE_ALLOW','')!r}  GATE_CAP={os.getenv('GATE_CAP') or '(default 75)'}")
        try:                                          # on-cap-breach policy: fail-closed by default; downgrade names a $0 lane
            from ... import route_utility as _ru
            _pol = _ru.breach_policy()
            if _pol == "downgrade":
                _a, _t, _w = _ru.breach_decision()
                print(f"  on-breach : 🔁 downgrade — {_w}" if _a == "downgrade" else f"  on-breach : 🔁 downgrade set, but {_w}")
            else:
                print("  on-breach : ⛔ refuse (fail-closed) — set caps.on_breach=downgrade to name a $0 lane instead")
        except Exception:
            pass
        try:
            from openai.resources import files as of
            oai = getattr(of.Files.create, "_spend_gated", False)
        except Exception:
            oai = "n/a (SDK absent)"
        try:
            from anthropic.resources.messages import batches as ab
            ant = getattr(ab.Batches.create, "_spend_gated", False)
        except Exception:
            ant = "n/a (SDK absent)"
        print(f"  patched   : openai={oai} anthropic={ant}")
        # API keys — a proper setup check (this is what would have CAUGHT the repo-move break: cwd-relative .env
        # silently lost the keys, so reconcile/report saw no provider data). Show found + where from.
        try:
            from ... import config
            try:                                           # CACHED liveness ($0): a resolved key that last FAILED to reach
                from ... import reliability as _rel          # its provider is NOT 'valid' — cross-reference so the key line
                _down = {d["resource"]: d for d in _rel.health_reds() if d.get("kind") == "metered"}  # never reads green
            except Exception:
                _down = {}
            for _line in _render_key_status_lines(config.provider_key_status(), _down):
                print(_line)
        except Exception:
            pass
        if cmd == "doctor":
            # The existing key-status health read above initializes its store;
            # inspect recorded judge health only after that read has completed.
            _judge_cause = _report_doctor_eval_judge_policy()
            if _judge_cause is not None:
                _doctor_causes.append(_judge_cause)
                from ... import reliability as _doctor_reliability
                _judge_result = {"causes": [_judge_cause]}
                _doctor_reliability.sweep_outcome(_judge_result)
                print(f"  readiness : {_judge_result['label']}")
            _launchd_health = {"jobs": []}
            try:
                from spendguard.platform import platform_accessors as _launchd_accessors
                _launchd_health = _launchd_accessors.resolve_launchd_host_health()
                print(f"  launchd   : {_launchd_health['status']}")
                for _launchd_job in _launchd_health['jobs']:
                    print(f"              {_launchd_job['label']}: {_launchd_job['status']} — {_launchd_job['detail']}")
                    if _launchd_job.get('remediation'):
                        print(f"                remedy: {_launchd_job['remediation']}")
            except Exception as _launchd_error:
                print(f"  launchd   : UNKNOWN — health check failed ({type(_launchd_error).__name__})")
            try:
                from ... import claudecode as _cc_residency
                from spendguard.analyze.spend_reporting.receipt_cli import registered_cli_command_name
                for _res_line in _cc_residency.residency_summary_lines(registered_cli_command_name('residency_refresh')):
                    print("  " + _res_line)
            except Exception:
                print("  residency : UNKNOWN — transcript analysis could not run")
            try:
                from ... import delegate_router as _delegate_router
                print("  " + _delegate_router.delegation_doctor_line())
            except Exception as _delegation_error:
                print(f"  delegation lanes ready: UNKNOWN — check could not run ({type(_delegation_error).__name__})")
            # SaaS push readiness — confirm THIS repo will independently push to the aggregation server.
            try:
                from ...egress import saas_accessors as _saas_accessors
                c = _saas_accessors.resolve_saas_connection()
                ok, reason = _saas_accessors.resolve_ready()
                if c.get("enabled"):
                    print(f"  saas      : {'🟢 ' + reason if ok else '🔴 ' + reason}  url={c.get('url') or '(unset)'}")
                    cok, cwhy = _saas_accessors.resolve_contributor_ok()
                    print(f"  push-as   : project={c.get('project') or '(git repo name)'}  "
                          f"contributor={'🟢' if cok else '🔴'} {_saas_accessors.resolve_contributor() or '(unresolved)'}  "
                          f"visibility={c.get('visibility', 'private')}")
                    if not cok:
                        print(f"    ⚠ {cwhy}")
                else:
                    print("  saas      : ⚪ off (set up a per-repo .spendguard.json to push this repo to the server)")
            except Exception:
                pass
            try:                                   # ungoverned spend (bypass detection) — CACHED verdict.
                # A health check must be FAST: the live leak computation pulls ~30 days of provider billing
                # (measured 3.5 min) and runs in report/close, which persist it as a
                # byproduct. Read that, show its AGE; no cache = honest UNKNOWN, never a silent skip.
                # `spendguard doctor --live` forces the full pull.
                from ... import ledger_sync
                _print_cached_batch_completeness(ledger_sync)
                if live:
                    line = ledger_sync.leak_line()
                    print(f"  ledger    : {line}" if line else "  ledger    : (nothing to compare yet)")
                else:
                    cached = ledger_sync.cached_leak_line()
                    _refresh_missing = _launchd_accessors.resolve_missing_leak_cache_refresh_job(_launchd_health)
                    if cached is None:
                        print("  ledger    : leak status UNKNOWN — " + (_refresh_missing["detail"] if _refresh_missing else "run `spendguard doctor --live`"))
                    else:
                        cline, age = cached
                        cline = _doctor_cached_ledger_coverage(cline)
                        age_s = f"{age/3600:.1f}h" if age >= 3600 else f"{age/60:.0f}m"
                        stale_label = "STALE — " if age > ledger_sync.LEAK_CACHE_STALE_AFTER_SECONDS else ""
                        print(f"  ledger    : {stale_label}{cline or 'nothing to compare'}  (as of {age_s} ago — "
                              f"{_doctor_leak_refresh_hint(stale_label, _refresh_missing)})")
            except Exception:
                print("  ledger    : leak status UNKNOWN — check could not run")
            try:                                          # COST×TOKEN cross-check: the ledger cost column is what
                from ... import cost_integrity              # every $ figure rests on; a cost PROVABLY above the max
                for _l in cost_integrity.cost_integrity_lines():   # token price = under-recorded tokens, caught here
                    print("  integrity : " + _l)          # BEFORE it is quoted as verified (always ≥1 line: green+
            except Exception as _cie:                     # coverage / UNKNOWN on read-fail / 🔴 per impossible bucket)
                # the check itself erroring must NOT let the status silently VANISH (that reads as clean) — say UNKNOWN
                print(f"  integrity : ⚪ UNKNOWN — cost×token cross-check could not run ({str(_cie)[:120]})")
            try:                                          # subscription-lane activation: silent-by-design at call
                from spendguard.platform import platform_accessors as _platform_accessors
                for _ln in _platform_accessors.resolve_lane_summary_lines():
                    print("  " + _ln)
            except Exception:
                pass
            try:                                          # CONFIG HYGIENE: a configured lane/tier/advisor model that is
                from . import model_preflight as _mpf     # UNPRICED or unserved silently bleeds UNPRICED spend (codex.
                #                                            strong=gpt-6-sol did exactly this) — surface it EVERY doctor.
                _pf = _mpf.preflight_models(_mpf.configured_specs(), correct=False)   # $0: cached served+pricing, no agentic call
                _bad = [r for r in _pf if not r["usable"]]
                if _bad:
                    print(f"  model ids : 🔴 {len(_bad)} configured id(s) NOT callable as written — fix before they bleed UNPRICED:")
                    for _r in _bad[:6]:
                        print(f"              {_r['spec']}: {_r['note']}")
                else:
                    print(f"  model ids : 🟢 all {len(_pf)} configured ids served (or unchecked) + priced")
            except Exception:
                print("  model ids : ⚪ UNKNOWN — configured-model preflight could not run")
            try:                                          # OVERAGE NUDGE: when a plan lane is at/below its warn
                from spendguard.platform import platform_accessors as _platform_accessors
                _nudge = _platform_accessors.resolve_overage_nudge_line(do_fetch=False)
                if _nudge:
                    print("  " + _nudge)
            except Exception:
                pass
            try:
                from . import plan_admission as _plan_admit
                for _risk in _plan_admit.risks():
                    if _risk.get("overage_unknown"):
                        print(f"  plan axis : ⚪ {_risk['lane']} overage UNKNOWN (cached status absent/stale; "
                              "diagnostics never run a full-ledger refresh)")
                    if _risk.get("at_risk"):
                        _pct = _risk.get("remaining_pct")
                        _why = "PAID OVERAGE" if _risk.get("paid_overage") else (f"{_pct}% left" if _pct is not None else "remaining unknown")
                        print(f"  plan axis : 🔴 {_risk['lane']} {_why} — labelled discretionary calls reroute or REFUSE")
            except Exception:
                print("  plan axis : ⚪ UNKNOWN — admission risk state could not be read")
            from spendguard.analyze.spend_reporting.receipt_cli import stop_receipt_upgrade_notice
            _receipt_upgrade = stop_receipt_upgrade_notice()
            if _receipt_upgrade:
                print(_receipt_upgrade)
            try:                                          # BULK-LANE SURFACE: an estate can migrate its bulk onto
                from ... import tier_config                 # bulk_delegate, pass every check, and STILL route 100% to
                _tc = tier_config.tier_config_report()    # the metered API if advisor.tiers is unset — inert while the
                _settlement_backlog = _tc["settlement_backlog"]
                if _settlement_backlog["count"]:
                    print(f"  settlement backlog: {_settlement_backlog['count']} outstanding; "
                          f"oldest {_settlement_backlog['oldest_age_s']:.1f}s (this process)")
                _print_doctor_executor_pool_health(_settlement_backlog)
                if not _tc["configured"]:                 # code looks protected. doctor is where that becomes visible.
                    print("  bulk lanes: 🔴 NOT CONFIGURED — advisor.tiers unset, so a --tier bulk_delegate fan refuses every task.")
                    if _tc["idle"]:
                        print(f"              idle capacity available: {', '.join(_tc['idle'])}")
                    print("              declare: `spendguard tiers set <group> <model…>`  (`spendguard tiers` shows status)")
                else:
                    _bad = [g for g, d in _tc["groups"].items() if not d["lanes"] or d["unpriced"]]
                    print(f"  bulk lanes: {'🔴' if _bad else '🟢'} "
                          + " · ".join(f"{g}→{len(d['lanes'])} lane(s)" for g, d in _tc["groups"].items()))
                    if _tc["issues"]:
                        _more = f" (+{len(_tc['issues']) - 1} more; `spendguard tiers`)" if len(_tc["issues"]) > 1 else ""
                        print(f"              ⚠ {_tc['issues'][0]}{_more}")
                    # REACHABILITY: 🟢-configured is NOT proof a lane CLI accepts the declared id — a rejected model
                    # silently meters (the inertness one level below the config report). Surface the last probe.
                    _rrows, _ = tier_config.cached_reachability()
                    _unreached = [r for r in (_rrows or []) if not r["served"]]
                    if _rrows is None:
                        print("              reachability UNPROBED — `spendguard tiers --probe` checks each lane CLI ACCEPTS its declared model ($0)")
                    elif _unreached:
                        print(f"              🔴 {len(_unreached)} declared model(s) REJECTED by their lane CLI → SILENTLY METER: "
                              + ", ".join(f"{r['lane']}→{r['model']}" for r in _unreached[:3])
                              + "  (`spendguard tiers --probe` for detail)")
            except Exception:
                pass
            # MODEL-METADATA BACKBONE: the LiteLLM limits cache output_cap clamps to; its silent EMPTY state once
            # disabled the clamp, so doctor surfaces it. SAME fast-by-default rule as the ledger check above — a
            # health check must NOT block or mutate on its default path: `doctor` reads only the LOCAL cache
            # freshness ($0, no network, no heal), while `doctor --live` runs the full backbone audit (its
            # capability-completeness leg reaches the org `/v1/models`) and AUTO-HEALS an absent/empty cache. The
            # live pull used to run on the DEFAULT path, so whenever that server was slow/unreachable it blocked
            # ~1.4–2.6s and blew doctor's <2s health-check budget — the regression test_gate_cli guards.
            try:
                from ... import metadata_audit
                if live:
                    mr = metadata_audit.backbone_health()
                    if not mr["cache"]["present"]:        # AUTO-HEAL an absent/empty cache by adopting the table now
                        try:
                            from ... import sync as _sync
                            _sync.sync()
                            import importlib
                            from ... import pricing as _pr
                            importlib.reload(_pr)
                            mr = metadata_audit.backbone_health()
                        except Exception:
                            pass
                    _c = mr["cache"]
                    _drift = f" · {len(mr['drift'])} cap(s) DRIFTED below published" if mr["drift"] else ""
                    print(f"  metadata  : {'🟢' if mr['ok'] else '🟡'} LiteLLM limits cache {_c['models']} models, "
                          f"age {_c['age_days']}d{_drift}" + ("" if mr["ok"] else " — run `spendguard metadata`"))
                else:
                    _c = metadata_audit._cache_health()   # LOCAL-only: cache freshness/breadth — no network, no heal
                    _age = f"age {_c['age_days']}d" if _c["age_days"] is not None else "age n/a"
                    print(f"  metadata  : {'🟢' if _c['ok'] else '🟡'} LiteLLM limits cache {_c['models']} models, "
                          f"{_age}" + ("" if _c["ok"] else " — `spendguard metadata` or `spendguard doctor --live` (heals)"))
            except Exception:
                pass
            try:                                          # PRICE-TABLE FRESHNESS: pricing.freshness() computes it but
                from ... import pricing as _pr              # nothing surfaced it — a stale $/token silently misprices
                _v, _age, _stale, _pending = _pr.freshness()  # every estimate until someone notices.
                if _age is None:
                    print(f"  pricing   : ⚪ curated verify date unparseable ({_v})")
                elif _stale:
                    print(f"  pricing   : 🟡 curated prices verified {_v} — {_age}d old (> {_pr.STALE_AFTER_DAYS}d "
                          f"threshold); re-verify vs the provider pages, then `spendguard sync-prices` + `spendguard "
                          f"cross-check` to corroborate against LiteLLM + OpenRouter")
                else:
                    print(f"  pricing   : 🟢 curated prices verified {_v} ({_age}d old, < {_pr.STALE_AFTER_DAYS}d)")
                _print_served_model_vendor_check_notice(_pending)
            except Exception:
                pass
            try:                                          # import-name shadowing: reported HERE (the diagnostic
                from importlib.metadata import packages_distributions
                _sh = [distribution for distribution in sorted(
                    packages_distributions().get("spendguard", []) or []
                ) if distribution.replace("_", "-").lower() != "llm-spendguard"]
                if _sh:
                    print(f"  package   : ⚠ `spendguard` is also provided by {_sh} — last install wins, so this "
                          f"may not be llm-spendguard. Usually a stale pre-rename egg-info; remove it or "
                          f"`pip uninstall {' '.join(_sh)}`.")
            except Exception:
                pass
    # Editable metadata lag is advisory; independently detected install integrity gaps still bind.
    from ... import reliability as _doctor_reliability
    if cmd == "doctor" and (_consumer_install_drift_found or _doctor_startup_gate_gap_found
                            or _advisor_unpriced_cap_binds):
        _doctor_causes.append({"kind": "unreviewed", "source": "doctor", "reason": "diagnostic integrity gap"})
    return _doctor_reliability.derive_health_outcome(_doctor_causes)["exit_code"]


_cli = control_gate_runtime


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1] if len(sys.argv) > 1 else "status",
                  live="--live" in sys.argv[2:]))


from ...store.reference_data import reference_data_accessors as _reference_data_accessors

_reference_data_accessors.set_deliberate_stop_resolver(lambda *a, **k: is_deliberate_stop(*a, **k))

_admission_accessors.set_governed_bulk_resolver(lambda: governed_bulk)
_admission_accessors.set_refuse_opted_out_capped_intent_resolver(refuse_opted_out_capped_intent)
_admission_accessors.set__any_patched_resolver(lambda *a, **k: _any_patched(*a, **k))
_admission_accessors.set__cap_resolver(lambda *a, **k: _cap(*a, **k))
_admission_accessors.set__content_tokens_resolver(lambda *a, **k: _content_tokens(*a, **k))
_admission_accessors.set_count_received_stream_output_resolver(count_received_stream_output)
_admission_accessors.set__disabled_resolver(lambda *a, **k: _disabled(*a, **k))
_admission_accessors.set__enforcement_armed_resolver(lambda *a, **k: _enforcement_armed(*a, **k))
_admission_accessors.set__gate_warn_once_resolver(lambda *a, **k: _gate_warn_once(*a, **k))
_admission_accessors.set__log_resolver(lambda *a, **k: _log(*a, **k))
_admission_accessors.set__emit_resolver(lambda *a, **k: _emit(*a, **k))
_admission_accessors.set__provider_of_resolver(lambda *a, **k: _provider_of(*a, **k))
_admission_accessors.set__prompt_text_resolver(lambda *a, **k: _prompt_text(*a, **k))
_admission_accessors.set__output_text_resolver(lambda *a, **k: _output_text(*a, **k))
_admission_accessors.set__finish_resolver(lambda *a, **k: _finish(*a, **k))
_admission_accessors.set__warn_implausible_resolver(lambda *a, **k: _warn_implausible(*a, **k))
_admission_accessors.set__budget_record_resolver(lambda *a, **k: _budget_record(*a, **k))
_admission_accessors.set__meta_intent_resolver(lambda *a, **k: _meta_intent(*a, **k))
_admission_accessors.set__stream_out_estimate_resolver(lambda *a, **k: _stream_out_estimate(*a, **k))
_admission_accessors.set__embed_per_item_max_resolver(lambda *a, **k: _embed_per_item_max(*a, **k))
_admission_accessors.set__usage_bearer_resolver(lambda *a, **k: _usage_bearer(*a, **k))
_admission_accessors.set__cached_in_resolver(lambda *a, **k: _cached_in(*a, **k))
_admission_accessors.set__cache_creation_resolver(lambda *a, **k: _cache_creation(*a, **k))
_admission_accessors.set__rt_reasoning_report_resolver(lambda *a, **k: _rt_reasoning_report(*a, **k))
_admission_accessors.set__tool_fee_count_resolver(lambda *a, **k: _tool_fee_count(*a, **k))
_admission_accessors.set__warn_unpriced_unit_resolver(lambda *a, **k: _warn_unpriced_unit(*a, **k))
_admission_accessors.set_budget_basis_estimate_resolver(lambda *a, **k: budget_basis_estimate(*a, **k))
_admission_accessors.set_budget_basis_billed_resolver(lambda *a, **k: budget_basis_billed(*a, **k))
_admission_accessors.set__StreamProxy_resolver(lambda *a, **k: _StreamProxy(*a, **k))
_admission_accessors.set__AsyncStreamProxy_resolver(lambda *a, **k: _AsyncStreamProxy(*a, **k))
_admission_accessors.set__est_oai_embeddings_resolver(lambda: _est_oai_embeddings)
_admission_accessors.set__act_oai_chat_resolver(lambda: _act_oai_chat)
_admission_accessors.set__act_oai_resp_resolver(lambda: _act_oai_resp)
_admission_accessors.set__act_oai_embeddings_resolver(lambda: _act_oai_embeddings)
from . import budget as _admission_budget  # noqa: E402
from . import bulkgate as _admission_bulkgate  # noqa: E402

_admission_accessors.set_budget_record_meta_resolver(
    lambda *a, **k: _admission_budget.record_meta(*a, **k))
_admission_accessors.set_budget_record_unpriced_resolver(
    lambda *a, **k: _admission_budget.record_unpriced(*a, **k))
_admission_accessors.set_bulkgate_sig_resolver(
    lambda *a, **k: _admission_bulkgate.sig(*a, **k))
_admission_accessors.set_bulkgate_note_response_resolver(
    lambda *a, **k: _admission_bulkgate.note_response(*a, **k))
_admission_accessors.set_guard_record_saving_resolver(
    lambda *a, **k: _record_prompt_cache_saving(*a, **k))
budget_record_meta = _admission_budget.record_meta
budget_record_unpriced = _admission_budget.record_unpriced
bulkgate_sig = _admission_bulkgate.sig
bulkgate_note_response = _admission_bulkgate.note_response
guard_record_saving = _record_prompt_cache_saving
_admission_accessors.set__register_gate_package_postimport_resolver(lambda *a, **k: _register_gate_package_postimport(*a, **k))
_admission_accessors.set__rt_precheck_resolver(lambda *a, **k: _rt_precheck(*a, **k))
_admission_accessors.set_core_gated_sdk_packages_resolver(lambda *a, **k: core_gated_sdk_packages(*a, **k))
_admission_accessors.set_deliberate_stop_types_resolver(lambda *a, **k: deliberate_stop_types(*a, **k))
_admission_accessors.set_estimate_message_batch_resolver(lambda *a, **k: estimate_message_batch(*a, **k))
_admission_accessors.set_gate_external_resolver(lambda *a, **k: gate_external(*a, **k))
_admission_accessors.set_gated_sdk_modules_resolver(lambda *a, **k: gated_sdk_modules(*a, **k))
_admission_accessors.set_install_resolver(lambda *a, **k: install(*a, **k))
_admission_accessors.set_intent_cap_refusals_resolver(lambda *a, **k: intent_cap_refusals(*a, **k))
_admission_accessors.set_is_deliberate_stop_resolver(lambda *a, **k: is_deliberate_stop(*a, **k))
_admission_accessors.set_record_accepted_batch_estimate_resolver(lambda *a, **k: record_accepted_batch_estimate(*a, **k))
_admission_accessors.set_refuse_metered_resolver(lambda *a, **k: refuse_metered(*a, **k))
_admission_accessors.set_register_resolver(lambda *a, **k: register(*a, **k))
_admission_accessors.set_require_resolver(lambda *a, **k: require(*a, **k))
_admission_accessors.set_ungated_fans_resolver(lambda *a, **k: ungated_fans(*a, **k))


from .spend_refusal_error import GateBlocked, LaneUnavailableRefusal


class PlanQuotaRefusal(RuntimeError):
    """A deliberate refusal before subscription-plan quota is consumed."""


class PlanQuotaExhaustedRefusal(PlanQuotaRefusal):
    """Known remaining plan quota cannot cover the requested work."""


class LaneBulkInputError(ValueError):
    """The supplied lane fan inputs cannot describe a valid run."""

    reason_class = "input_error"
"""Typed, stable subprocess failure records for lane fans.

The numeric codes and reason strings are a public CLI contract. Provider details remain
in ``message``; they are never inspected to determine a reason class.
"""


GATE_NOT_SATISFIED = "gate_not_satisfied"
QUOTA_EXHAUSTED = "quota_exhausted"
QUOTA_ADMISSION_REFUSED = "quota_admission_refused"
LANE_UNAVAILABLE = "lane_unavailable"
BILLED_CALL_REFUSED = "billed_call_refused"
FAN_FAILED = "fan_failed"
UNCLASSIFIED = "unclassified"
INPUT_ERROR = "input_error"
RESILIENCE_REFUSED = "resilience_refused"

LANE_REFUSAL_EXIT_CODES = {
    GATE_NOT_SATISFIED: 20,
    QUOTA_EXHAUSTED: 21,
    QUOTA_ADMISSION_REFUSED: 25,
    LANE_UNAVAILABLE: 22,
    BILLED_CALL_REFUSED: 23,
    FAN_FAILED: 24,
    UNCLASSIFIED: 26,
    INPUT_ERROR: 27,
    RESILIENCE_REFUSED: 28,
}


def lane_refusal_record(error, *, intent, count, threshold, signature, gate_status_reason=None, lane=None):
    """Translate source exception identity into a JSON-ready refusal and exit code."""
    if isinstance(error, GateBlocked):
        reason_class = GATE_NOT_SATISFIED
    elif isinstance(error, PlanQuotaExhaustedRefusal):
        reason_class = QUOTA_EXHAUSTED
    elif isinstance(error, PlanQuotaRefusal):
        reason_class = QUOTA_ADMISSION_REFUSED
    elif isinstance(error, LaneUnavailableRefusal):
        reason_class = LANE_UNAVAILABLE
    elif isinstance(error, MeteredCallRefused):
        reason_class = BILLED_CALL_REFUSED
    else:
        reason_class = getattr(error, "reason_class", UNCLASSIFIED)
        if reason_class not in LANE_REFUSAL_EXIT_CODES:
            reason_class = UNCLASSIFIED
    record = {"type": "refusal", "reason_class": reason_class, "message": str(error),
              "intent": intent, "count": count, "threshold": threshold, "signature": signature,
              "gate_status_reason": gate_status_reason, "lane": lane}
    for field in ("blocked_party", "judge_model", "remedy_config_key", "remedy_cli_option"):
        if hasattr(error, field):
            record[field] = getattr(error, field)
    return record, LANE_REFUSAL_EXIT_CODES[reason_class]


def lane_failed_result_record(row, *, intent, count, threshold, signature):
    """Translate a failed row's preserved source type; unknown errors stay generic."""
    reason_class = row.get("refusal_class")
    if reason_class not in LANE_REFUSAL_EXIT_CODES:
        reason_class = UNCLASSIFIED
    record = {"type": "refusal", "reason_class": reason_class, "message": row.get("error") or row.get("reason"),
              "intent": intent, "count": count, "threshold": threshold, "signature": signature,
              "gate_status_reason": None, "lane": row.get("lane")}
    return record, LANE_REFUSAL_EXIT_CODES[reason_class]


from . import admission_accessors as _refusal_accessors

_refusal_accessors.set_lane_refusal_record_resolver(lane_refusal_record)
_refusal_accessors.set_lane_failed_result_record_resolver(lane_failed_result_record)
_refusal_accessors.set_lane_bulk_input_error_resolver(lambda: LaneBulkInputError)
from spendguard.platform import platform_accessors as _quota_platform_accessors

_quota_platform_accessors.set_plan_quota_refusal_resolver(lambda: PlanQuotaRefusal)
_quota_platform_accessors.set_plan_quota_exhausted_refusal_resolver(lambda: PlanQuotaExhaustedRefusal)
_refusal_accessors.set_plan_quota_refusal_resolver(lambda: PlanQuotaRefusal)
_refusal_accessors.set_plan_quota_exhausted_refusal_resolver(lambda: PlanQuotaExhaustedRefusal)

_refusal_accessors.set_lane_unavailable_reason_resolver(lambda: LANE_UNAVAILABLE)

_admission_accessors.set_record_metered_success_for_intent_caps_resolver(record_metered_success_for_intent_caps)

_admission_accessors.set_account_provider_error_usage_resolver(account_provider_error_usage)
_admission_accessors.set_provider_error_usage_resolver(provider_error_usage)
