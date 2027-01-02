"""ONE gated entry point for calling any vendor — with a TYPED outcome, a TOTAL deadline, and a fan-out that
cannot report a consensus it did not get.

Every rule here comes from a measured failure, not a preference:

  • A review harness ran 3h30m. kimi and glm raised APIConnectionError, opus and gpt-5.5 returned nothing, and
    the merge step republished the previous run byte-identically (45,401 bytes) while logging "45 findings from
    4 reviewers". Absence read as success, one level above the reviewer.
  • max_tokens at 8k truncated silently; at 4k returned HTTP 200 with zero characters and was logged as a
    success; removed entirely, kimi generated toward a 1,048,576-token ceiling until it timed out.
  • max_retries=3 with a long per-attempt timeout produced that 3h30m run: a deadline checked only BETWEEN
    attempts cannot bound a call that never returns.

THE CENTRAL INVARIANT: it is structurally impossible for a truncated or empty response to reach a caller as a
successful one. `ok` is the only kind carrying text, and it is only ever constructed after both checks pass.
That is enforced by construction — `Result.text` raises on any other kind — not by remembering to check.

WHAT THIS DOES NOT DO: it does not construct vendor clients. `adapters` already owns that, along with key
resolution, subscription lanes, and per-call metering. This is the typed, bounded, recorded shell around it —
extending what exists rather than growing a second client layer to drift from the first.
"""
import spendguard.manage.admission.spend_refusal_error as _admission_refusal_errors
import hashlib
import functools
import json
import os
import sys
import random
import concurrent.futures as cf
import contextvars
import threading
import time
import warnings

from .execution_accessors import (  # noqa: F401  (public home re-exports include constants unused internally)
    _GEMINI_REASONING_TIERS, _split_gemini_reasoning, listed_gemini_tier, resolve__compose_gemini_reasoning,
    DEADLINE_EXCEEDED, EMPTY, FAILURES, GATE_REFUSED, GOVERNOR_UNAVAILABLE, KINDS, OK, OVERLOADED,
    PAYLOAD_REJECTED, PREFLIGHT_UNMET, REFUSED, RETRYABLE, SCHEMA_VIOLATION,
    TRANSPORT_ERROR, TRUNCATED, UNFUNDED, NotOk, Result, run_id,
)
from ... import config

# IN-PROCESS transient-retry budget: how many times call() re-tries a RETRYABLE outcome (a broken connection or a
# 429/529 overload) on the SAME vendor/model within ONE synchronous call, bounded ALWAYS by the total deadline_s.
# Kept SMALL on purpose: with exponential backoff, more in-process tries just block a realtime caller to its full
# deadline on a persistently-down vendor (measured — retry=10 timed the failure-matrix suite out at the 60s deadline).
# The "retry up to 10 to ENSURE success" guarantee Ash asked for lives on the DURABLE QUEUE
# (lane_queue.MAX_ATTEMPTS_DEFAULT=10), which re-enqueues ASYNCHRONOUSLY across executions without blocking the caller —
# a queued call therefore gets up to (in-process 3) x (queue 10) tries. DETERMINISTIC failures (payload_rejected,
# refused, truncated, schema, unfunded, deadline) are not in RETRYABLE and break on the first occurrence regardless.
IN_PROCESS_RETRY_ATTEMPTS = 3

def anthropic_message_reply(message):
    """Read both Anthropic reply shapes; a cutoff or refusal is never complete."""
    reason = getattr(message, "stop_reason", None)
    if reason in ("max_tokens", "refusal", "pause_turn"):
        return None, "Anthropic reply stopped with %s" % reason
    blocks = getattr(message, "content", None) or ()
    tool_inputs = [getattr(block, "input", None) for block in blocks
                   if getattr(block, "type", None) == "tool_use"]
    if tool_inputs:
        return json.dumps(tool_inputs[0]), None
    return "".join(getattr(block, "text", "") or "" for block in blocks
                   if getattr(block, "type", None) == "text"), None


def merge_anthropic_batch_schema(params, schema, name, model):
    """Put the shared schema request and any full prompt fallback into a batch row."""
    from .schema import json_schema_request
    schema_request = json_schema_request("anthropic", schema, name=name, model=model,
                                         output_config=params.get("output_config"), route="batch_messages")
    schema_prompt = schema_request.pop("_schema_prompt", None)
    schema_request.pop("_schema_fallback_reason", None)
    if schema_prompt:
        params["messages"][-1]["content"] += "\n" + schema_prompt
    params.update(schema_request)

_lock = threading.RLock()
_warned_successor_pairs = set()
# The shed-to-metered + deadline-split policy for a saturated $0 lane lives in ONE place — dispatch.admit (shared by
# this module's call() and adapters.call(governed=True)). LANE_QUEUE_SHARE moved there with it.


class BadBound(ValueError):
    """A caller supplied a bound that MEASUREMENT says will destroy the call. Raised before anything is sent.

    This exists because the failure kept recurring and it was never a knowledge problem. Every call site is a
    fresh chance to type a number, and a wrong one does not announce itself: max_tokens=2000 on kimi-k3
    returned HTTP 200 with ZERO characters on 19 of 20 calls (reasoning consumed the budget), and a probe
    written hours after that lesson still hardcoded 600. Advice in a docstring loses to a literal at the call
    site, every time. So the library refuses the literal instead of describing why it is wrong.

    The way to never see this: do not pass a bound. Omit max_tokens and the measured one is used."""


def _sha(s):
    return hashlib.sha256((s or "").encode("utf-8", "ignore")).hexdigest()[:16]


# Documented provider identifiers for "we declined this request", checked against the structured error a
# provider returns. NOT an attempt to interpret arbitrary prose — an unmatched error stays a transport fault.
_POLICY_MARKERS = ("content_policy_violation", "content_filter", "invalid_prompt", "high risk",
                   "safety", "prohibited_content", "content_policy")


# Documented provider identifiers for "this account cannot pay". Same discipline as _POLICY_MARKERS: the
# provider's own error text on a 402/429, never an interpretation of arbitrary prose.
_BILLING_MARKERS = ("insufficient balance", "insufficient_quota", "insufficient credit", "no resource package",
                    "exceeded your current quota", "billing_hard_limit_reached", "payment required",
                    "credit balance is too low", "please recharge")


def _is_unfunded(err):
    """True only when the provider says the ACCOUNT cannot pay, on a status that means it.

    WHY THIS IS ITS OWN KIND. A 429 is normally rate-limiting — transient, and retrying is exactly right.
    But a 429 carrying "Insufficient balance ... Please recharge" is permanent until a human acts, and the
    two were the same bucket. MEASURED: z.ai returned it on all 10 files of a review wave. The panel retried
    each one, reported `transport_error`, and produced a run that looked like it had four reviewers while
    it had three — the findings gate then counted agreement out of a denominator that was quietly wrong.

    An unfunded vendor is also the one failure a person can FIX in thirty seconds, and it was being
    reported in the same words as a network blip nobody can do anything about."""
    if not err:
        return False
    t = str(err).lower()
    if not any(x in t for x in ("402", "429", "payment", "quota", "balance", "billing")):
        return False
    return any(m in t for m in _BILLING_MARKERS)


def _is_policy_rejection(err):
    """True only when the provider's own error names a policy decision. Returns False on anything ambiguous:
    mislabelling a transport blip as a refusal would suppress the retry that fixes it."""
    if not err:
        return False
    t = str(err).lower()
    if "error code: 4" not in t and "400" not in t and "403" not in t:
        return False                              # 5xx / timeouts / connection resets are transport, always
    return any(m in t for m in _POLICY_MARKERS)


# Exception CLASS names (a structured signal, never message prose) that mean the vendor did not ANSWER within
# the budget — a DEADLINE — as opposed to the connection breaking or being refused, which stays a transport
# fault. The SDKs wrap an httpx timeout as APITimeoutError; a raw httpx timeout surfaces its own class.
_DEADLINE_EXC_TYPES = ("APITimeoutError", "ReadTimeout", "PoolTimeout", "WriteTimeout", "TimeoutException",
                       "TimeoutError", "Timeout")


def _retry_after_s(v):
    """A provider's Retry-After header → seconds to wait, or None. FORMAT parsing on a fixed contract: either an
    integer number of seconds, or an HTTP-date. When present it is the vendor telling us exactly how long to hold
    off on a 429/529, so it takes precedence over our own backoff."""
    if v is None:
        return None
    s = str(v).strip()
    try:
        return max(0.0, float(s))                         # the common form: a number of seconds
    except ValueError:
        pass
    try:
        import email.utils as _eut
        dt = _eut.parsedate_to_datetime(s)
        if dt is not None:
            # HTTP-date is an absolute wall-clock instant, so compare it to wall time.
            return max(0.0, dt.timestamp() - time.time())
    except Exception:
        pass
    return None


def _classify(r, want_text=True):
    """(kind, stop_reason) from an adapters result. Parsing declared fields, not inferring intent."""
    # A DELIBERATE SPEND-GATE REFUSAL is not a vendor outcome at all — _attempt marked it (deliberate_stop, decided by
    # the canonical gate.resolve_is_deliberate_stop authority). Classify it GATE_REFUSED (non-retryable, .text raises) FIRST, so
    # a budget/meta/RT cap is never talked into transport_error and retried against the very cap that refused it.
    if r.get("deliberate_stop"):
        return GATE_REFUSED, "spend_gate_refused"
    # A PREFLIGHT failure the runner flagged (e.g. an unknown/unregistered provider like 'google' when the id is
    # 'gemini') is DETERMINISTIC — the call can never be made, so it must classify PREFLIGHT_UNMET (non-retryable),
    # never a transport_error a retry loop would re-run against the same bad config.
    if r.get("preflight_unmet"):
        return PREFLIGHT_UNMET, r.get("finish_reason") or "preflight_unmet"
    # AN EXPLICIT TRUNCATION IS A TRUNCATION, NOT A TRANSPORT FAULT — even though adapters attaches an `error`
    # string to it after raising the cap and re-asking (retries exhausted). Labeling it TRUNCATED rather than
    # transport_error is what keeps fan_out's coverage report honest about WHY the vendor didn't answer, and —
    # with Result.text raising on TRUNCATED — is the last guard that stops a cut-off body being read as "no
    # findings" (measured: a truncated kimi review scored as a clean/empty result, a coverage lie).
    if r.get("truncated") is True:
        return TRUNCATED, r.get("finish_reason")
    if r.get("error_type") == "RefusedReply" or (r.get("finish_reason") or "").lower() in ("content_filter", "refusal", "safety"):
        return REFUSED, r.get("finish_reason")
    if r.get("error"):
        # A DEADLINE IS NOT A TRANSPORT FAULT. The vendor connected and simply did not answer within the budget
        # (the join abandoned it, or the client read-timeout fired) — distinct from the connection breaking.
        # Told apart by the exception TYPE adapters preserved (error_type), or the abandon flag from _attempt —
        # never the message prose. This is what lets fan_out's coverage report distinguish "too slow" from
        # "unreachable" instead of one opaque transport_error, and (unlike transport) it is NOT retried: the
        # budget that was going to be spent already has been.
        if r.get("deadline") or (r.get("error_type") in _DEADLINE_EXC_TYPES):
            return DEADLINE_EXCEEDED, r.get("finish_reason")
        # A PROVIDER-SIDE POLICY REJECTION IS A REFUSAL, NOT A TRANSPORT FAULT. The distinction is not
        # cosmetic: transport faults are RETRIED, and a deterministic policy rejection retried three times
        # is three times the latency and three times nothing. Measured on Moonshot — a source-code payload
        # over ~16,000 chars returns HTTP 400 "the request was rejected because it was considered high
        # risk" (param: prompt), every time, and the retries changed nothing.
        # This reads the provider's own structured error fields (an HTTP status and a documented error
        # identifier), which is FORMAT parsing on a fixed contract. It is deliberately conservative: an
        # unrecognised 400 stays a transport error rather than being talked into a category.
        from spendguard.manage.token_operations import LANE_PROMPT_OVER_CARRYING_LIMIT
        from .subscription_cli_results import CONSUMPTION_NOT_CONSUMED_WHOLE
        if r.get("prompt_consumption") == CONSUMPTION_NOT_CONSUMED_WHOLE:
            return PAYLOAD_REJECTED, r.get("reason")      # the lane's program cut an oversized prompt
        if r.get("reason") == LANE_PROMPT_OVER_CARRYING_LIMIT:
            return PAYLOAD_REJECTED, r.get("reason")      # refused before the call: the route cannot carry it
        if _is_unfunded(r.get("error")):
            # Checked FIRST: it arrives on a 429, which the transport path would otherwise retry forever.
            return UNFUNDED, "account_cannot_pay"
        if _is_policy_rejection(r.get("error")):
            return REFUSED, "policy_rejection"
        # STATUS-CODE taxonomy — a structured signal from the provider, PARSED not interpreted. Unfunded 429s and
        # policy 4xx are already split off above; the rest splits by code:
        #   429 / 529     → OVERLOADED       — rate-limited / overloaded: TRANSIENT, retry (honoring Retry-After).
        #   400/413/414 (bad or oversized request) · 401/403 (auth) → PAYLOAD_REJECTED — PERMANENT: retrying an
        #     oversized prompt or a bad key changes nothing, so it must NOT ride the transport retry loop and burn
        #     the deadline (measured: Moonshot rejects a >~16k-char prompt with a 400, every time).
        # An unknown/absent status stays TRANSPORT_ERROR (a reset / other 5xx) — deliberately conservative.
        if r.get("_usage_recorded") or r.get("in_tok") or r.get("out_tok") or r.get("text"):
            return PAYLOAD_REJECTED, r.get("finish_reason")
        st = r.get("status_code")
        if st in (429, 529):
            return OVERLOADED, r.get("finish_reason")
        if st in (400, 401, 403, 413, 414):
            return PAYLOAD_REJECTED, r.get("finish_reason")
        return TRANSPORT_ERROR, r.get("finish_reason")
    fr = (r.get("finish_reason") or "").lower()
    txt = r.get("text")
    if fr in ("length", "max_tokens"):
        return TRUNCATED, r.get("finish_reason")
    if fr in ("content_filter", "refusal", "safety"):
        return REFUSED, r.get("finish_reason")
    if want_text and not (txt or "").strip():
        # HTTP 200, zero characters. This is the one that logged as success and read as "no findings".
        return EMPTY, r.get("finish_reason")
    return OK, r.get("finish_reason")


def _emit_exhausted(res, attempts_made, deadline_s):
    """LOUD, unmissable signal that a call is returning as a TERMINAL FAILURE — every allowed retry (or the deadline)
    is spent and NO result was obtained. Ash's #6: '0 fails; anything that exhausts retries → state it very loudly.'
    Goes to stderr as one line; the outcome is ALSO on the ledger (record_call stamps outcome + disposition='failed'),
    so the failure is both seen live and queryable after. Never raises into the call."""
    try:
        import sys as _sys
        print(f"[spendguard] ⛔ CALL FAILED after {attempts_made} attempt(s) within {deadline_s:.0f}s deadline: "
              f"{res.vendor}/{res.model} — {res.kind}: {(res.error or '')[:160]}. NO result obtained.",
              file=_sys.stderr, flush=True)
    except Exception:
        pass


def _restore_vendor_call_thread(fn):
    """Restore the entering context and release this call's admissions on every exit."""
    @functools.wraps(fn)
    def _restore_vendor_thread_result(*args, **kwargs):
        from spendguard.store.call_corpus import call_corpus_accessors as corpus
        from spendguard.manage.token_operations import dispatch
        before = dict(corpus.resolve_calls_current() or {})
        admission_depth = len(dispatch._held())
        try:
            return fn(*args, **kwargs)
        finally:
            try:
                dispatch.release_admissions_after(admission_depth)
            finally:
                corpus._local.ctx = before
    return _restore_vendor_thread_result


@_restore_vendor_call_thread
def call(vendor, model, prompt, *, deadline_s, purpose="", system=None, max_tokens=None, schema=None,
         attempts=IN_PROCESS_RETRY_ATTEMPTS, backoff_s=2.0, reasoning=None, no_metered_fallback=False):
    """Call ONE model, bounded by a TOTAL deadline, returning a typed Result. Never raises for a call failure.

    `no_metered_fallback=True` is the explicit $0-ONLY contract: any lane miss, including a down executor, returns a
    free error instead of billing. The default remains ensure-success: exhaust quality-proven $0 alternatives, then
    use the exact model's metered twin as a loud, ledger-accounted last resort.
    Default False = a $0 lane that errors or is too busy sheds to its metered twin so the call completes — burst
    behaves like isolation (see the dispatch shed below).

    INPUT invariant:  deadline_s > 0 and bounds the WHOLE call including every retry.
    OUTPUT invariant: a Result whose `.text` is readable ONLY when kind == 'ok'.

    `max_tokens` is a TERMINATION bound, not a cost control (billing is on tokens generated). It is sized from
    measurement — `expected_output`/`bulkgate.maxtokens` — never guessed, and never silently zero.
    """
    if not deadline_s or deadline_s <= 0:
        raise ValueError("deadline_s is required and must be > 0: an unbounded call is how a 3h30m run happens")
    # THE DEADLINE IS VALIDATED TOO. max_tokens got this guard and deadline_s did not, and the asymmetry cost
    # a whole experiment: a probe passed deadline_s=150 against a class whose calls really take 56-116s, and
    # most results came back `deadline_exceeded` — which reads as a vendor failure and is a caller mistake.
    # A deadline below what the class demonstrably needs is the same defect as a cap below what it produces:
    # deterministic, self-inflicted, and paid for (the input bills whether or not you wait for the answer).
    try:
        import spendguard.manage.admission.admission_accessors as bulkgate
        _lat = bulkgate.resolve_latency(sig=class_sig(model, purpose), model=model)
        _need = (float(_lat.get("p95") or 0)
                 if _lat and (_lat.get("n") or 0) >= MIN_BOUND_OBS else 0.0)
        # THE GUARD MAY NOT DEMAND MORE THAN THE ADVISOR IS ALLOWED TO PROPOSE. `time_budget` clamps every
        # proposal to the ceiling, so a class whose p95 exceeds the ceiling could satisfy neither: the advisor
        # returned the ceiling and this check rejected the ceiling, making the class permanently unservable with
        # ZERO attempts — which surfaces to the caller as a transport error, not as the arithmetic it is. A p95
        # above the hard ceiling is a statement that this class cannot be completed within the bound we are willing
        # to wait; the honest response is to run it AT the bound and let a genuinely slow call hit the deadline
        # (where it is recorded, censored from the percentiles, and sets a floor), not to refuse to try.
        _need = min(_need, _measured_deadline_bounds(vendor)[1])
        if _need and float(deadline_s) < _need:
            raise BadBound(
                f"{vendor}/{model}: deadline_s={float(deadline_s):.0f}s is below the measured p95 of "
                f"{_need:.0f}s for this call-class (n={_lat.get('n')}). The call would be abandoned after "
                f"the input was already billed. Omit it and size it from the PUBLIC advisor "
                f"adapters.deadline_for({model!r}, intent=..., in_chars=...), or pass a number above the "
                f"measurement deliberately.")
    except BadBound:
        raise
    except Exception:
        pass
    # INPUT BOUND, checked before a byte is sent, and INDEPENDENT of the output budget: this bounds the INPUT by
    # the model's INPUT window (max_input_tokens) and never touches max_tokens (set separately, below, from the
    # OUTPUT axis — a big input does not shrink the reply, nor a big reply the allowed input). The provider will
    # reject an over-window request anyway; the point is to fail here, naming the two numbers, instead of paying
    # for a round trip and reading a provider error that does not say which field was too big. Same rail as the
    # estimate-side impossibility check, and the SAME accurate, image-aware token count the gate uses (so a
    # base64 image is not miscounted as its raw text length, and a prose doc that fits is not false-refused by a
    # chars/4 over-count) — a per-request input above the published context window is a physical bound.
    try:
        from ... import pricing
        window = pricing.max_input_tokens(model)
        text = (system or "") + "\n" + (prompt or "")
        try:
            from spendguard.manage.admission.admission_accessors import resolve__content_tokens as _content_tokens
            approx_in = _content_tokens(text, provider=vendor, model=model)
        except Exception:
            approx_in = len(text) // 4      # rail fallback if the tokenizer is unavailable — never leaves the window unchecked
        if window and approx_in > int(window):
            raise BadBound(
                f"{vendor}/{model}: this request's input is ~{approx_in:,} tokens but the model's context "
                f"window is {int(window):,}. The provider would reject it. Split the work, or use a model "
                f"with a larger window — never trim the prompt silently, which changes the task.")
    except BadBound:
        raise
    except Exception:
        pass

    # THE OUTPUT BUDGET — spendguard OWNS it (adapters.output_budget; docs/CANONICAL_CONCERNS.json: output_budget). The
    # caller's max_tokens is IGNORED: max_output is a CEILING billed on ACTUAL tokens, so the budget is the model's
    # ceiling (the real published max, or the 32K floor) — a caller value can only ever set it too low and truncate. This
    # is the SAME home _call_guarded uses, so the vendor_call and adapters paths can never drift on the send budget.
    from . import execution_accessors
    max_tokens = execution_accessors.resolve_output_budget(model, vendor=vendor)
    # ATTRIBUTION AT THE CHOKEPOINT. `purpose` was recorded on every vendor_call result (400/400) and reached
    # the LEDGER on none of them: 533 of 535 calls in a $25.29 session had no intent, so the money could be
    # totalled and not explained. The information existed the whole time and never got to the consumer.
    #
    # The `caller` column made it worse, not better: fan_out runs vendors on a thread pool, so 450 calls and
    # $24.66 were attributed to `threading.py:run:1024` — the worker frame, not the work. Concurrency added
    # for speed silently destroyed the only attribution there was.
    #
    # Tagging here covers every caller at once, which is the point of having a chokepoint.
    _ctx = None
    if purpose:
        try:
            # Historical source guard wording: this was `calls as _calls`; the domain seam now fronts the same
            # context operation without importing calls, while preserving the attribution chokepoint below.
            from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
            _ctx = _call_corpus_accessors.resolve_calls_context(intent=purpose, chain=run_id())
            _ctx.__enter__()
        except Exception:
            _ctx = None
    started = time.monotonic()
    # DISPATCH ADMISSION via the shared brain dispatch.admit — the ONE owner of the shed-to-metered + deadline-split
    # policy (also used by adapters.call(governed=True), so the two entries can never drift). Bounds in-flight calls
    # per vendor/lane so a fan QUEUES instead of thrashing; a saturated $0 lane SHEDS to its metered twin (the same
    # destination a lane ERROR reaches in _call_once — burst behaves like isolation); a saturated METERED vendor, or
    # no_metered_fallback, is an honest DEADLINE, never a silent success. It sits at the attribution chokepoint.
    from ... import dispatch
    _adm = None
    try:
        _adm = dispatch.admit(vendor, model, deadline_s, no_metered_fallback=no_metered_fallback, shed=False)
        if not _adm.ok:
            _adm.release()
            _close_vendor_call_attribution(_ctx)
            return Result(_adm.refusal_kind, vendor, model, prompt_sha=_sha(prompt), purpose=purpose,
                          latency=time.monotonic() - started, error=_adm.error,
                          requested_deadline_s=deadline_s)
        _shed_metered = _adm.shed                      # a saturated $0 lane shed to metered → run this attempt metered_only
        sha = _sha(prompt)
    except BaseException:
        if _adm is not None:
            _adm.release()
        _close_vendor_call_attribution(_ctx)
        raise
    last = None
    # EVERY ATTEMPT BILLS. Returning only the final attempt's cost made retries invisible to the caller's
    # budget, so a hard stop could not stop anything — the run that found this thought it had spent $1.98
    # while the ledger recorded $13.12. The Result now carries what the CALL cost, not what its last try cost.
    billed = 0.0
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors  # per-attempt ledger linkage (root_call/attempt in context)
    _root_id = os.urandom(8).hex()                        # ROOT ledger id for THIS logical call — every try links to it
    try:
        _refuse_shed_vendor_fallback(_shed_metered, vendor, model)
        for attempt in range(1, max(1, int(attempts)) + 1):
            remaining = deadline_s - (time.monotonic() - started)
            if remaining <= 0:
                _res = Result(DEADLINE_EXCEEDED, vendor, model, prompt_sha=sha, purpose=purpose,
                              latency=time.monotonic() - started, attempts=attempt - 1,
                              error=f"total deadline {deadline_s}s exhausted after {attempt - 1} attempt(s)",
                              requested_deadline_s=deadline_s, applied_deadline_s=deadline_s,
                              deadline_basis="caller_timeout")
                _emit_exhausted(_res, attempt - 1, deadline_s)   # LOUD: the deadline stopped the retry loop (Ash #6) —
                _call_corpus_accessors.resolve_calls_clear_retry_context()                        # not a silent status return; also cleared before exit
                return _res
            # Stamp the retry linkage for THIS try onto the context; _attempt propagates it to the worker thread the
            # provider call runs on, so record_call (success via the gate, failure via the adapters chokepoint) links
            # every attempt back to _root_id — each retry its own ledger row (Ash's #2). Cleared in the finally below.
            _call_corpus_accessors.resolve_calls_set_context(root_call=_root_id, attempt=attempt)
            r = _attempt(vendor, model, prompt, system, max_tokens, remaining, schema=schema,
                         reasoning=reasoning, metered_only=_shed_metered, no_metered_fallback=no_metered_fallback)
            billed += float(r.get("cost") or 0.0)
            kind, stop = _classify(r)
            last = Result(kind, vendor, r.get("model") or model, text=r.get("text"), stop_reason=stop,
                          in_tok=r.get("in_tok"), out_tok=r.get("out_tok"),
                          cost=(billed if billed else r.get("cost")),
                          latency=time.monotonic() - started, error=r.get("error"), prompt_sha=sha, purpose=purpose,
                          http_status=r.get("status_code"), provider_error=r.get("provider_error"),
                          attempts=attempt,
                          in_tok_basis=r.get("in_tok_basis"), prompt_consumption=r.get("prompt_consumption"),
                          substitution_notice=r.get("substitution_notice"), setting_warnings=r.get("setting_warnings"),
                          # The adapter saw only what was LEFT of the deadline; the caller asked for deadline_s.
                          requested_deadline_s=deadline_s,
                          applied_deadline_s=r.get("applied_deadline_s"),
                          deadline_basis=r.get("deadline_basis"),
                          deadline_ceiling_s=r.get("deadline_ceiling_s"))
            # Retry only the TRANSIENT classes (a broken connection, or a 429/529 overload). A truncation, empty
            # body, refusal, PAYLOAD_REJECTED (a 400 on an oversized prompt), unfunded account, or blown deadline
            # is deterministic — repeating it just burns the deadline and the money for the same answer.
            if kind not in RETRYABLE or attempt >= attempts:
                break
            # Backoff = base·2^(attempt-1) with FULL JITTER (sleep a uniform fraction, so N callers retrying one
            # vendor's 429 don't re-collide in lockstep). An overload's Retry-After, when the vendor sends one,
            # is a FLOOR — it is the vendor saying exactly how long to wait. Never sleep past the total deadline.
            ra = _retry_after_s(r.get("retry_after"))
            if ra is not None:
                wait = ra + random.uniform(0.0, backoff_s)           # honor the vendor's floor + a little de-sync
            else:
                wait = random.uniform(0.0, backoff_s * (2 ** (attempt - 1)))
            wait = min(wait, max(0.0, deadline_s - (time.monotonic() - started)) - 0.05)
            if wait > 0:
                time.sleep(wait)
    finally:
        try:
            _adm.release()                           # free the governor slot (idempotent; a no-op when ungoverned)
        finally:
            try:
                _call_corpus_accessors.resolve_calls_clear_retry_context()
            finally:
                _close_vendor_call_attribution(_ctx)
    # Feed the TIME measurement on every outcome, the way note_response feeds the token one. A budget that is
    # only ever guessed can never improve; recorded, the next caller's deadline comes from what this vendor
    # actually does. Deadline hits are flagged so they are censored from the percentiles they would otherwise
    # drag downward — the ratchet that recommends ever-shorter deadlines the more calls it kills.
    # ONLY A CALL THAT DID THE WORK MEASURES THE WORK. A 400 comes back in under a second, and recording it
    # as a completed observation drags the class p99 toward zero — which shrinks the next budget, which makes
    # the next real call time out, which records another fast failure. A ratchet that tightens every time it
    # fires. Measured: 30 policy refusals on one class gave p50=0s, p99=10s and a budget of 30s (the floor),
    # against work that genuinely needs 15-30s per chunk. Deadline hits ARE recorded, censored, because they
    # set a floor: the work was at least that long. Every other failure is counted in the call log for the
    # reliability rate and contributes nothing to the timing distribution.
    if last is not None and (last.ok or last.kind == DEADLINE_EXCEEDED):
        try:
            import spendguard.manage.admission.admission_accessors as bulkgate
            bulkgate.resolve_note_latency(class_sig(model, purpose), model, last.latency, in_chars=len(prompt or ""),
                                  hit_deadline=(last.kind == DEADLINE_EXCEEDED))
        except Exception:
            pass
    if last is not None and last.ok and schema is not None:
        last = _apply_schema(last, schema)
    _persist(last)
    if last is not None and not last.ok:
        _emit_exhausted(last, last.attempts, deadline_s)   # LOUD: retries exhausted / deterministic fail (Ash #6)
    return last


def _close_vendor_call_attribution(context):
    """Close a manually entered attribution scope before an attempt can unwind."""
    if context is not None:
        try:
            context.__exit__(None, None, None)
        except Exception:
            pass


def _install_vendor_worker_attempt_context(parent_ctx, parent_caller, attempt_cancelled):
    """Propagate attribution when present and always install the ledger cancellation token."""
    from spendguard.store.call_corpus import call_corpus_accessors as corpus
    if parent_ctx or parent_caller:
        corpus.resolve_calls_set_context(
            intent=parent_ctx.get("intent"), chain=parent_ctx.get("chain"), who=parent_caller,
            root_call=parent_ctx.get("root_call"), attempt=parent_ctx.get("attempt"),
            call_class=parent_ctx.get("call_class"), origin_session=parent_ctx.get("origin_session"),
            requested_model=parent_ctx.get("requested_model"), redirect_reason=parent_ctx.get("redirect_reason"),
            resolved_lane=parent_ctx.get("resolved_lane"))
    corpus.resolve_calls_set_context(attempt_cancelled=attempt_cancelled)


def _attempt(vendor, model, prompt, system, max_tokens, budget_s, schema=None, reasoning=None,
             metered_only=False, no_metered_fallback=False):
    """One attempt, hard-bounded at `budget_s`. adapters.call has no timeout of its own, so the bound is
    enforced HERE by running it on a worker and abandoning it — a deadline checked only between attempts
    cannot bound a call that never returns, which is exactly what produced the 3h30m run.

    `metered_only` forces the metered API (a lane→metered shed already took the metered governor slot, so the
    lane must be skipped here too); `no_metered_fallback` is the $0-only opt-out (a lane miss stays a miss)."""
    from . import execution_accessors
    box = {}
    from spendguard.store.call_corpus.call_corpus_accessors import AttemptLedgerCancellation
    attempt_cancelled = AttemptLedgerCancellation()
    # CARRY THE CONTEXT ACROSS THE THREAD BOUNDARY. _call_corpus_accessors.resolve_calls_record_call() reads intent/chain from a THREAD-LOCAL
    # context, and this runs the adapter on a worker — so the tag is set on the calling thread and the ledger
    # row is written on another one, with an empty context. "Thread-local; safe under ThreadPool" is true for
    # isolation and precisely wrong for propagation: 533 of 535 calls in a $25.29 session were recorded with
    # no intent for exactly this reason, and the `caller` column showed `threading.py:run:1024` — the worker
    # frame — because the stack walk also happens on the wrong thread.
    try:
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
        _parent_ctx = dict(_call_corpus_accessors.resolve_calls_current() or {})
        _parent_caller = _parent_ctx.get("who") or _call_corpus_accessors.resolve_calls_caller()
    except Exception:
        _parent_ctx = {}
        _parent_caller = None

    def _run():
        try:
            _install_vendor_worker_attempt_context(_parent_ctx, _parent_caller, attempt_cancelled)
            box["r"] = execution_accessors.resolve_call(model if ":" in model else f"{vendor}:{model}", prompt,
                                     max_tokens=int(max_tokens), system=system,
                                     schema=schema if isinstance(schema, dict) else None,
                                     timeout_s=budget_s, reasoning=reasoning,
                                     metered_only=metered_only, no_metered_fallback=no_metered_fallback,
                                     no_substitution=True, _inherit_root_call=True)   # vendor_call NAMES a vendor — the lane bandit must
                                     #                         never swap it (a panel/adjudication would collapse)
        except Exception as e:                      # adapters says it never raises; believe it, verify anyway
            # A SpendGateRefused (budget/meta/RT/batch-1 cap) is a DELIBERATE spend stop, not a vendor fault. Ask the
            # ONE canonical authority (gate.resolve_is_deliberate_stop — the SSOT that owns which exceptions are refusals, so a
            # new refusal subclass is covered without editing anything here). Carry the original exception back
            # to the caller so no retry or fallback can mistake a refusal for a vendor failure.
            import spendguard.manage.admission.admission_accessors as _g
            if _g.resolve_is_deliberate_stop(e):
                box["stop"] = e
                return
            box["r"] = {"error": f"{type(e).__name__}: {e}", "text": None,
                        "error_type": type(e).__name__, "deliberate_stop": False,
                        **{name: getattr(e, name, None) for name in     # a typed lane refusal carries them
                           ("applied_deadline_s", "deadline_basis", "deadline_ceiling_s")}}

    attempt_context = contextvars.copy_context()
    t = threading.Thread(target=lambda: attempt_context.run(_run), daemon=True)
    t.start()
    try:
        t.join(timeout=budget_s)
    except BaseException:
        attempt_cancelled.set()
        raise
    if t.is_alive():
        attempt_cancelled.set()
        # deadline=True: this is the ABANDON the module was named for — the call ran the whole budget without
        # returning. _classify maps it to DEADLINE_EXCEEDED, not transport_error, and call() does not retry it.
        return {"error": f"no response within {budget_s:.0f}s (abandoned)", "text": None,
                "finish_reason": None, "deadline": True, "applied_deadline_s": budget_s,
                "deadline_basis": "caller_timeout"}
    if "stop" in box:
        raise box["stop"]
    return box.get("r") or {"error": "adapter returned nothing", "text": None}


def _apply_schema(res, schema):
    """Validate an ok result against the caller's declared shape. A violation is a FAILURE carrying the
    offending payload — never a silent {}."""
    from ... import output_contract
    ok, _salvaged, why = output_contract.check_item(res._text, schema)
    if ok:
        return res
    bad = Result(SCHEMA_VIOLATION, res.vendor, res.model, stop_reason=res.stop_reason, in_tok=res.in_tok,
                 out_tok=res.out_tok, cost=res.cost, latency=res.latency, error=why,
                 prompt_sha=res.prompt_sha, purpose=res.purpose, payload=res._text,
                 substitution_notice=res.substitution_notice, setting_warnings=res.setting_warnings,
                 **res.deadline_fields)
    return bad


def _log_path():
    return str(config.HOME / "vendor_calls.jsonl")


def _persist(res):
    """Append the call record. Freshness is the point: every row carries the run_id and wall time, so a merge
    step can prove an answer came from THIS run rather than republishing a previous one."""
    if res is None:
        return
    try:
        with _lock, open(_log_path(), "a") as fh:
            fh.write(json.dumps(res.as_row()) + "\n")
    except Exception:
        pass


class JobLock:
    """Per-(repo, job) exclusion so two runs cannot clobber each other's output. Stale locks (dead pid) are
    reclaimed; a live one is refused rather than silently shared."""

    def __init__(self, job, repo=None):
        import spendguard.manage.admission.admission_accessors as budget
        self.name = f"{(repo or budget.resolve__project() or 'repo')}:{job}"
        self.path = config.HOME / ("lock-" + hashlib.sha256(self.name.encode()).hexdigest()[:12] + ".json")

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                held = json.loads(self.path.read_text())
                os.kill(int(held["pid"]), 0)                    # signal 0 = "does this pid exist?"
                raise RuntimeError(f"{self.name} is already running (pid {held['pid']}, started "
                                   f"{held.get('started')}). Two runs would clobber each other's output.")
            except (OSError, ValueError, KeyError):
                pass                                            # stale lock from a dead process — reclaim it
        # raw-write-ok: a LOCKFILE, not data — ephemeral, unlinked on exit, and rebuilt trivially. Routing
        # it through update_json would be wrong in both directions: os.replace would clobber a lock another
        # process just took, and `~` backups of a pid file are noise. (Its check-then-write is racy under a
        # true concurrent start; that is a separate fix, not one to make silently while tidying writers.)
        # Persist a wall-clock instant so the lock start is meaningful outside this process.
        self.path.write_text(json.dumps({"pid": os.getpid(), "started": time.time(), "run": run_id()}))
        return self

    def __exit__(self, *exc):
        try:
            self.path.unlink()
        except Exception:
            pass
        return False


# Default API roots for the two vendors whose SDKs carry them implicitly (adapters records base_url=None for
# those). Named, not scattered: discovery needs a URL even when the SDK would have supplied one.
_DEFAULT_ROOT = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com/v1"}
_ANTHROPIC_VERSION = "2023-06-01"        # the version header their REST API requires


def _dispatch_form(mid):
    """A listed id in the DISPATCH form a caller actually requests. Gemini's /models lists ids as
    `models/gemini-3.7-flash`, while a request uses the bare `gemini-3.7-flash`; without stripping that fixed
    listing prefix, `serves()` compares a bare id against a prefixed list and reports every served Gemini model as
    ABSENT (measured: serves('gemini','gemini-3.7-flash') was False for a live model). A fixed-prefix strip —
    format normalisation, not a decision about meaning, and not a hardcoded model list."""
    s = str(mid or "")
    return s[len("models/"):] if s.startswith("models/") else s


def list_models(vendor, timeout_s=20):
    """What this vendor SERVES right now — {"vendor", "models": [{id, max_output_tokens?}], "error"}. Ids are the
    DISPATCH form (the string a request uses), so a caller can compare a requested id against this list directly.

    INPUT invariant:  a vendor key present in adapters.PROVIDERS with a resolvable key.
    OUTPUT invariant: `models` lists ids the vendor itself returned. NEVER a guess — the whole point is that a
    caller stops hardcoding an id it has not confirmed exists (a guessed one 404'd).
    Free: a GET against /models. No tokens, no generation, no spend."""
    import urllib.request
    from . import execution_accessors
    spec = execution_accessors.PROVIDERS.get(str(vendor).strip().lower())
    if not spec:
        return {"vendor": vendor, "models": [], "error": f"unknown vendor {vendor!r}"}
    key = config.api_key(spec["key_env"])
    if not key:
        return {"vendor": vendor, "models": [], "error": f"no key ({spec['key_env']})"}
    root = (spec.get("base_url") or _DEFAULT_ROOT.get(spec["kind"]) or "").rstrip("/")
    if not root:
        return {"vendor": vendor, "models": [], "error": "no base_url and no default root for this kind"}
    hdr = ({"x-api-key": key, "anthropic-version": _ANTHROPIC_VERSION} if spec["kind"] == "anthropic"
           else {"Authorization": "Bearer " + key})
    try:
        req = urllib.request.Request(root + "/models", headers=hdr)
        with urllib.request.urlopen(req, context=config.ssl_context(), timeout=timeout_s) as response:
            body = json.loads(response.read())
    except Exception as e:
        return {"vendor": vendor, "models": [], "error": f"{type(e).__name__}: {str(e)[:120]}"}
    rows = body.get("data") if isinstance(body, dict) else body
    out = []
    for m in (rows or []):
        if not isinstance(m, dict):
            continue
        mid = m.get("id") or m.get("name")
        if not mid:
            continue
        mid = _dispatch_form(mid)      # the DISPATCH form (strip Gemini's `models/` listing prefix) — a non-empty
        #                                id stays non-empty, so the guard above still owns the id-less case
        # Some OpenAI-compatible vendors expose limits on the listing; take them ONLY when present.
        lim = m.get("max_output_tokens") or m.get("max_tokens") or None
        out.append({"id": mid, "max_output_tokens": int(lim) if isinstance(lim, (int, float)) and lim else None})
    return {"vendor": vendor, "models": sorted(out, key=lambda r: r["id"]), "error": None}


def serves(vendor, model):
    """True/False/None — does this vendor serve this id RIGHT NOW? None when discovery itself failed, which is
    'we could not check', not 'no' (absence is unknown, never a verdict). LIVE (a /models GET); the pre-flight
    below reads a cache first and only calls this to CONFIRM a would-be rejection."""
    d = list_models(vendor)
    if d["error"]:
        return None
    ids = {m["id"] for m in d["models"]}
    return model in ids or model.split(":", 1)[-1] in ids


def served_check(vendor, model):
    """'served' | 'stale' | 'unchecked' for a DISPATCH pre-flight — the wired, cache-first form of serves().

    CACHE-FIRST, so the common path is $0 with NO per-call latency: the served-list cache (catalog, kept fresh by
    the sync cadence) answers a served id outright. A miss is never a rejection on its own — a stale cache must not
    cause a false 'stale', so a miss is CONFIRMED LIVE via serves() before it is ever called stale. And when there
    is no cached list at all for this vendor, the pre-flight stays DORMANT ('unchecked', pass through) rather than
    doing a live /models GET on the hot path — the sync cadence is what populates it. 'unchecked' is also what a
    live discovery failure yields: a can't-check is never turned into a 'no' (the same rule _input_fits states).

    BOTH NAMESPACES: a subscription lane serves under its OWN id namespace (agy's gemini ids carry a reasoning-tier
    suffix the metered /models list never returns), so the fast-path also honours catalog.lane_model_ids. Without
    this, serves() would live-confirm an agy id against the METERED /models, not find it, and wrongly call a
    perfectly-served lane id 'stale' — so the live confirm runs ONLY when a metered list exists and misses (a lane
    id absent from the metered namespace is expected, never stale)."""
    from spendguard.store.reference_data import reference_data_accessors
    ids = reference_data_accessors.resolve_live_model_ids(vendor)
    lane_ids = reference_data_accessors.resolve_lane_model_ids(vendor)
    if ids is None and lane_ids is None:
        return "unchecked"                             # no maintained list of EITHER kind → dormant, no live fetch
    bare = model.split(":", 1)[-1]
    if model in (ids or ()) or bare in (ids or ()) or model in (lane_ids or ()) or bare in (lane_ids or ()):
        return "served"                                # $0 fast path — a fresh cache (metered OR lane) says served
    if ids is None:
        return "unchecked"                             # only a lane list exists and lacks this id → cannot metered-confirm
    live = serves(vendor, model)                       # metered cache HAS the vendor but not this id → CONFIRM LIVE
    return "served" if live is True else ("unchecked" if live is None else "stale")


def closest_served(vendor, stale_model):
    """(same_model_id | None, live_ids) — the currently-served id that names the SAME model as a stale one, decided
    AGENTICALLY by price_identity_judge._same_model_as_ours (alias/version identity is a MEANING call — never a string-distance
    match), plus the live served list for context. Best-effort; any failure returns (None, live_ids or []). The
    agentic call is tiny and fires ONLY on the refusal path (a stale id), never on the $0 served fast-path — so the
    pre-flight itself stays $0 (a catalog read) and only a confirmed-stale dispatch pays for one identity judgement."""
    d = list_models(vendor)
    live = [m["id"] for m in d["models"]] if not d.get("error") else []
    if not live:
        return None, []
    try:
        from . import price_identity_judge
        resolved, _ = price_identity_judge._same_model_as_ours(
            [stale_model], live, run=True, fact_key="served_id"
        )
        return resolved.get(stale_model), live
    except Exception as e:
        # A DELIBERATE stop from the tiny identity call — the spend gate, a budget cap, or a drawn-on-purpose dispatch
        # deadline — must PROPAGATE, never be downgraded to 'uncorrectable' (which would let a caller keep spending
        # past the very cap that fired). The CONCEPT is named in one place; any other failure (transient/lookup) →
        # correction unknown, and the $0 served fast-path already passed so the caller still has the live list.
        import spendguard.manage.admission.admission_accessors as gate
        if isinstance(e, gate.resolve_deliberate_stop_types()):
            raise
        return None, live


_SYS_SERVED_SUBSTITUTE = (
    "You pick the SERVED model that best delivers what a caller asked for, when the vendor does not serve the exact "
    "id they named. The requested id may be a phantom, a renamed alias, or a base name whose served forms carry "
    "suffixes. Choose the single served id closest in family, tier, and capability to the request — it need NOT be "
    "identical. Among the candidates that genuinely deliver the request, pick the CHEAPEST (prices are given), and "
    "prefer one at or below the stated price bound; prefer a PRICED id over an UNPRICED one. If no served id is a "
    "reasonable substitute, answer null; never force a bad match or trade away the needed capability just to save a "
    "cent.")


BATCH_UNSERVED_LANE = "openai-batch"


def known_unserved_reason(vendor, requested, target_lane=None, reasoning=None):
    """Return the catalog or lane fact that makes this request unservable, if known."""
    from spendguard.store.reference_data import model_record, reference_data_accessors

    bare = requested.removeprefix(f"{vendor}:")
    from ... import models
    rejected = models.facts(bare).get(f"model_not_found:{target_lane or vendor}")
    if rejected and rejected[0]:
        return "model_not_found"
    record = model_record(bare, route=target_lane) or {}
    import datetime
    capabilities = record.get("capabilities") or {}
    if reference_data_accessors.resolve_catalog_model_stopped(record) or (not record.get("availability") and (
            record.get("retired_alias_of") or record.get("retired") or
            (capabilities.get("shutdown_date") and
             capabilities["shutdown_date"] <= datetime.datetime.now(datetime.timezone.utc).date().isoformat()) or
            capabilities.get("served_successor_id"))):
        return "retired"
    if target_lane and bare in (reference_data_accessors.resolve_lane_unserved_ids(target_lane) or ()):
        return "not_served_on_lane"
    if target_lane:
        listing = reference_data_accessors.resolve_lane_listing_model_ids(target_lane)
        if listing is not None and (listing or record.get("availability")):
            listed_id = (resolve__compose_gemini_reasoning(bare, reasoning, listing=None)
                         if vendor == "gemini" and target_lane == "gemini" else bare)
            if listed_id not in listing:
                return "not_served_on_lane"
    if not target_lane and served_check(vendor, bare) == "stale":
        return "model_not_found"
    return None


def is_model_not_found_result(result):
    """Recognize documented structured provider codes, without interpreting error prose."""
    if isinstance(result, BaseException):
        result = {"code": getattr(result, "code", None),
                  "provider_error": getattr(result, "body", None) or str(result)}
    if not isinstance(result, dict):
        return False
    codes = {"model_not_found", "unsupported_model", "model_not_supported", "unsupported-model"}
    if result.get("error_code") in codes or result.get("code") in codes:
        return True
    detail = result.get("provider_error", result.get("error"))
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except (TypeError, ValueError):
            return False
    return isinstance(detail, dict) and (
        detail.get("code") in codes or is_model_not_found_result(detail.get("error")))


def resolve_unserved_model(vendor, requested, *, reason, target_lane=None, reasoning=None):
    """Select and describe a successor for the common request decision.

    This existing selection seam also serves batch collection recovery. It owns the
    chain traversal and disclosure; request admission and typed rejection live in
    resolve_request_successor, so a collected row cannot accidentally resend itself.
    """
    from ... import pricing
    from spendguard.store.reference_data import model_record, reference_data_accessors
    record = model_record(requested, route=target_lane) or {}
    declared_kind = (record.get("availability") or {}).get("kind")
    mode = (record.get("capabilities") or {}).get("mode")
    reason = reason or known_unserved_reason(vendor, requested, target_lane=target_lane, reasoning=reasoning)
    if not reason:
        return requested, None
    used, decision = served_substitute(vendor, requested, target_lane=target_lane, force=True,
                                       reasoning=reasoning)
    if used == requested:
        if not record.get("availability") and target_lane is None:
            # Legacy identity links still resolve at the existing canonical-send boundary.
            return requested, None
        approved = (record.get("successor") or {}).get("id")
        return requested, {"requested_model": requested, "model_used": approved or requested,
            "reason": reason, "basis": decision or "approved replacement unavailable on this route",
            "price_per_mtok": None, "price_delta_per_mtok": {"input": None, "output": None}}
    successor = (model_record(requested, route=target_lane) or {}).get("successor") or {}
    downgraded = False
    if vendor == "gemini" and target_lane == "gemini":
        requested_tier = reasoning if reasoning in _GEMINI_REASONING_TIERS else _split_gemini_reasoning(requested)[1]
        selected, actual_tier = listed_gemini_tier(
            used, requested_tier, reference_data_accessors.resolve_lane_listing_model_ids("gemini") or ())
        if selected:
            used = selected
            if requested_tier and actual_tier != requested_tier:
                downgraded = True
                decision = f"{decision or 'served candidate'}; requested tier {requested_tier} unavailable, using {actual_tier}"
    successor_id = successor.get("id")
    if successor_id == used or (successor_id and vendor == "gemini" and target_lane == "gemini" and
                                _split_gemini_reasoning(used)[0] == successor_id):
        basis = f"catalog:{requested}:successor:{successor.get('decided', 'undated')}; {successor.get('basis', '')}"
        if downgraded:
            basis += f"; {decision}"
    elif successor_id:
        basis = f"catalog:{requested}:successor:{successor.get('decided', 'undated')}; {successor.get('basis', '')}; {decision}"
    else:
        basis = f"substitute decision: {decision or 'served candidate'}"
    def rate(model):
        try:
            return pricing.price(model, provider=vendor)
        except KeyError:
            return {}

    old_rate, new_rate = rate(requested), rate(used)
    delta = {label: (new_rate.get(key) - old_rate.get(key)
                     if old_rate.get(key) is not None and new_rate.get(key) is not None else None)
             for label, key in (("input", "in_"), ("output", "out"))}
    notice = {"requested_model": requested, "model_used": used, "reason": reason,
              "basis": basis, "price_per_mtok": new_rate or None, "price_delta_per_mtok": delta}
    if declared_kind == "embedding" or mode == "embedding":
        notice["warning"] = "Stored vectors must be made again with the new model; vector spaces cannot be mixed."
    warn_successor_substitution(notice)
    return used, notice


def resolve_request_successor(provider, requested, result, *, lane=None, reasoning=None, rejected=None,
                              unavailable=None, kind=None, validate_kind_only=False, require_offered=False):
    """Decide the wire model and caller disclosure before construction, or once after a typed rejection.

    Catalog answers precede discretionary resolution. Pins constrain vendor and offering, never preserve a
    stopped name. A result already carrying a substitution cannot trigger another vendor retry.
    """
    from spendguard.store.reference_data import model_record, reference_data_accessors

    vendor = provider
    requested = requested.removeprefix(f"{vendor}:")
    record = model_record(requested, route=lane) or {}
    declared_kind = (record.get("availability") or {}).get("kind")
    mode = (record.get("capabilities") or {}).get("mode")
    if kind == "chat" and (declared_kind not in (None, "text") or mode in (
            "embedding", "rerank", "moderation", "audio", "speech", "image", "video", "live", "other")):
        result["error"] = f"{requested} is a {declared_kind or mode} model and cannot answer a chat prompt"
        return requested
    if validate_kind_only:
        return requested
    from ...manage.admission.admission_accessors import resolve_provider_error_usage as provider_error_usage
    charged = (rejected.get("_usage_recorded") if isinstance(rejected, dict)
               else provider_error_usage(rejected) is not None)
    if charged:
        return requested
    typed_rejection = is_model_not_found_result(rejected)
    if typed_rejection:
        from ... import models
        if record.get("availability"):
            fact_route = vendor if lane == BATCH_UNSERVED_LANE else lane or vendor
            models.add_fact(requested, f"model_not_found:{fact_route}", True,
                            source="provider:model_not_found", verified=True)
        if result.get("substitution_notice"):
            result["error"] = f"{requested}: model_not_found; replacement already attempted"
            return requested
        unavailable = "model_not_found"
    if lane == BATCH_UNSERVED_LANE and requested in (reference_data_accessors.resolve_lane_unserved_ids(lane) or ()):
        unavailable = unavailable or "model_not_found"
    reason = unavailable or (known_unserved_reason(vendor, requested) if lane == BATCH_UNSERVED_LANE else
                             known_unserved_reason(vendor, requested, target_lane=lane, reasoning=reasoning))
    if not reason:
        return requested
    used, notice = resolve_unserved_model(vendor, requested, reason=reason,
                                          target_lane=lane, reasoning=reasoning)
    if used == requested and not record.get("availability") and not require_offered:
        # Unapproved identities retain the established lane-history recovery path.
        return requested
    if notice:
        result["substitution_notice"] = notice
        if used == requested:
            result["error"] = (f"{requested}: {notice['reason']}; approved replacement "
                               f"{notice['model_used']} is unavailable on this route; no offered successor")
    elif used == requested and reason and record.get("availability"):
        result["error"] = f"{requested}: {reason}; no offered successor"
    return used


def warn_successor_substitution(notice):
    """Warn once per requested and used model pair for this process."""
    pair = (notice["requested_model"], notice["model_used"])
    with _lock:
        if pair in _warned_successor_pairs:
            return
        _warned_successor_pairs.add(pair)
    price_message = f"new price per Mtok: {notice.get('price_per_mtok') or 'not known'}; "
    message = (f"[spendguard] {pair[0]} was replaced by {pair[1]}: {notice['reason']} "
               f"({notice['basis']}); {price_message}price delta per Mtok: {notice['price_delta_per_mtok']}")
    try:
        warnings.warn(message, UserWarning, stacklevel=2)
    except UserWarning:
        # Warning promotion is a caller diagnostic policy, not a transport failure.
        print(message, file=sys.stderr)


def resolve_delegate_model_successor(vendor, model, lane):
    """Resolve and announce a configured delegate model before estimating or executing it."""
    result = {}
    used = resolve_request_successor(vendor, model, result, lane=lane, kind="chat")
    if result.get("error"):
        result.setdefault("substitution_notice", {})["error"] = result["error"]
    return used, result.get("substitution_notice")


def listed_substitute_candidates(vendor, requested, target_lane, reasoning):
    """Read served lane names and constrain Gemini choices to the requested tier or below."""
    from spendguard.store.reference_data import reference_data_accessors

    declared = {reference_data_accessors.resolve_lane_model_for_tier(target_lane, tier)
                for tier in ("cheap", "strong")}
    unserved = set(reference_data_accessors.resolve_lane_unserved_ids(target_lane) or [])
    candidates = sorted((set(reference_data_accessors.resolve_lane_model_ids(target_lane) or []) | declared)
                        - unserved - {None, ""})
    listing = reference_data_accessors.resolve_lane_listing_model_ids(target_lane)
    if listing is not None:
        candidates = sorted(set(listing) - unserved)
    if vendor != "gemini" or target_lane != "gemini":
        return candidates
    requested_tier = (reasoning if reasoning in _GEMINI_REASONING_TIERS else
                      _split_gemini_reasoning(requested)[1])
    if requested_tier:
        eligible = set(_GEMINI_REASONING_TIERS[:_GEMINI_REASONING_TIERS.index(requested_tier) + 1])
        candidates = [candidate for candidate in candidates
                      if _split_gemini_reasoning(candidate)[1] in eligible]
    return candidates


def catalogued_served_successor(vendor, requested, target_lane, reasoning, candidates):
    """Use a catalog successor only when its same-vendor lane spelling is currently listed."""
    from spendguard.store.reference_data import model_record, reference_data_accessors

    record = model_record(requested, route=target_lane) or {}
    successor = (record.get("successor") or {}).get("id")
    visited = {requested}
    listing = (reference_data_accessors.resolve_lane_listing_model_ids(target_lane)
               if target_lane and target_lane != BATCH_UNSERVED_LANE else None)
    while successor:
        target = model_record(successor, route=target_lane) or {}
        if successor in visited or (target.get("availability") and target.get("provider") != vendor):
            return None
        visited.add(successor)
        listed_successor = (listed_gemini_tier(successor, reasoning or _split_gemini_reasoning(requested)[1], listing)[0]
                            if listing is not None and vendor == "gemini" and target_lane == "gemini"
                            else successor)
        if not listed_successor:
            successor = (target.get("successor") or {}).get("id")
            continue
        unavailable = (known_unserved_reason(vendor, listed_successor, target_lane, reasoning)
                       if target.get("availability") or target_lane or successor not in candidates else None)
        if not reference_data_accessors.resolve_catalog_model_stopped(target) and not unavailable:
            if listing is not None and listed_successor not in listing:
                successor = (target.get("successor") or {}).get("id")
                continue
            if listing is not None:
                return listed_successor
            break
        successor = (target.get("successor") or {}).get("id")
    if successor and candidates and vendor == "gemini" and target_lane == "gemini":
        requested_tier = reasoning or _split_gemini_reasoning(requested)[1]
        successor, _ = listed_gemini_tier(successor, requested_tier, candidates)
    return successor


def acceptance_lane_served_model(vendor, requested, lane):
    """Resolve a release check and its estimate to the same listed catalog successor, without a call."""
    if not requested:
        return None, None
    decision = {}
    successor = resolve_request_successor(vendor, requested, decision, lane=lane, kind="chat", require_offered=True)
    if decision.get("error"):
        return None, decision["error"]
    notice = decision.get("substitution_notice")
    return successor, (f"replaced configured {vendor}:{requested} with {vendor}:{successor}: {notice['reason']}"
                       if notice else None)


def approved_catalog_substitution(vendor, requested, target_lane, force, reasoning):
    """Return a recorded answer before the discretionary substitute chooser or its price bound."""
    from spendguard.store.reference_data import model_record
    if not force and served_check(vendor, requested) in ("served", "unchecked"):
        return requested, None
    approved = model_record(requested, route=target_lane) or {}
    availability = approved.get("availability") or {}
    if not availability:
        return None
    if availability.get("reason") and not approved.get("successor"):
        return requested, availability["reason"]
    target = catalogued_served_successor(vendor, requested, target_lane, reasoning, ())
    if target:
        return target, "owner-approved same-vendor catalog successor"
    if approved.get("availability") and approved.get("successor"):
        return requested, "approved successor chain has no offered model on this route"
    return None


def served_substitute(vendor, requested, *, target_lane=None, force=False, reasoning=None):
    """(served_id, reason) — the served model that best delivers what `requested` asked for, chosen AGENTICALLY when
    `vendor` does not serve `requested`, or (requested, None) when it is already served (nothing to resolve).

    The TRANSPARENT, intent-matching sibling of closest_served. closest_served answers 'the SAME model under its
    current name' (strict IDENTITY — it returns None for gpt-5.6, because gpt-5.6-sol/luna/terra are DISTINCT
    models); served_substitute answers 'the best SERVED model for what you asked', which is what a caller needs when
    the exact id is a phantom with distinct siblings. It is an LLM judgement, RECORDED (per-model fact
    'served_substitute') so it is one-time + auditable, and the caller SURFACES it (resolved_from) — never a silent
    swap. Candidates are restricted to the target lane, or the metered catalog when no lane is selected.
    A deliberate stop from the tiny call propagates; any other failure →
    (requested, None), so a resolver hiccup degrades to the honest unserved path, never a crash."""
    import json as _json
    import re as _re
    from ... import config, models as _models, pricing
    from spendguard.store.reference_data import reference_data_accessors
    recorded_answer = approved_catalog_substitution(vendor, requested, target_lane, force, reasoning)
    if recorded_answer is not None:
        return recorded_answer
    if target_lane:
        cands = listed_substitute_candidates(vendor, requested, target_lane, reasoning)
    else:
        cands = sorted(set(reference_data_accessors.resolve_live_model_ids(vendor) or []))
    if force:
        cands = [candidate for candidate in cands if candidate != requested]
    rec = _models.facts(requested).get("served_substitute")
    rejected_reason = ""
    if rec is not None:
        val, src = rec[0], (rec[2] if len(rec) > 2 else "")
        reason = src.split("::", 1)[1].strip() if isinstance(src, str) and "::" in src else None
        if val and val not in cands:
            rejected_reason = f"cached substitute {val} is not served by {target_lane or vendor}"
    successor = catalogued_served_successor(vendor, requested, target_lane, reasoning, cands)
    if successor in cands:
        if rec is not None and rec[0] == successor:
            return successor, reason
        reason = f"catalog successor served by {target_lane or vendor}"
        if rejected_reason:
            reason += f"; {rejected_reason}"
        _models.add_fact(requested, "served_substitute", successor, confidence=0.9,
                         source=f"catalog successor :: {reason}", verified=False)
        return successor, reason
    if not target_lane and successor:
        from spendguard.store.reference_data import model_record
        successor_record = model_record(successor) or {}
        if successor_record.get("provider") == vendor:
            return successor, "vendor-named catalog successor; live model listing unavailable"
    if rec is not None and rec[0] and not rejected_reason:
        return rec[0], reason
    if rec is not None and not rec[0] and not target_lane and not force:
        return requested, None
    if not cands:
        if rejected_reason:
            config.warn_once(f"[spendguard] {rejected_reason}; no served substitute candidates")
        return requested, None                        # no served id to choose from → dispatch errors honestly
    from . import execution_accessors
    import spendguard.manage.admission.admission_accessors as gate
    import spendguard.manage.admission.admission_accessors as plan_admission
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors

    # ECONOMIC BOUND for the substitute: the requested model's RATE is the cost the caller implicitly ACCEPTED by
    # naming it (the ANCHOR). Rank every candidate by its MEASURED per-token rate from the pricing catalog — a
    # weighted-average $/Mtok at a representative 2:1 in:out mix ((2*in_ + out)/3) — so the resolver prefers the
    # CHEAPEST served id that still delivers the capability AND whose rate is <= anchor x 1.25 (strict + a small
    # cushion). This is a RELATIVE yardstick read from catalog DATA, NEVER a dollar quote built from invented token
    # counts (a literal count fed to a cost fn is how $34 was quoted for a $380 run); the shared scale cancels in the
    # candidate/anchor ratio and the bound. An UNPRICED candidate is deprioritised — resolving to unpriced just moves
    # the problem. When the requested id is itself unpriced (no anchor), there is no ceiling, so pick the cheapest
    # PRICED id that delivers. The capability match stays the model's judgement; the bound is enforced below too.
    def _nom(mid):
        try:
            row = pricing.price(mid)                       # raw per-token RATE row ($/Mtok) — DATA, not a cost: no counts
            pin, pout = row.get("in_"), row.get("out")
            return float((2 * pin + pout) / 3.0) if (pin is not None and pout is not None) else None
        except Exception:
            return None

    _anchor = _nom(requested)
    _CUSHION = 1.25
    _ceiling = (_anchor * _CUSHION) if _anchor else None
    _prices = {c: _nom(c) for c in cands}

    def _price_tag(c):
        p = _prices.get(c)
        if p is None:
            return f"  {c}  (UNPRICED — avoid unless nothing priced delivers)"
        over = (_ceiling is not None and p > _ceiling)
        return f"  {c}  (rate ${p:.2f}/Mtok{' — OVER the rate bound' if over else ''})"

    _econ = (f"Economic bound: the requested model's blended rate is ${_anchor:.2f}/Mtok; prefer a substitute at or "
             f"below ${_ceiling:.2f}/Mtok (that rate x1.25)." if _anchor else
             "The requested model is UNPRICED, so there is no price anchor — pick the CHEAPEST priced id that delivers.")
    prompt = (f"Vendor: {vendor}\nRequested (NOT served by this vendor): {requested}\n\n"
              f"{_econ}\nPick the CHEAPEST served id that still delivers what the requested model was for; prefer a "
              f"PRICED id (never an UNPRICED one if a priced id delivers). Served ids (with nominal price):\n"
              + "\n".join(_price_tag(c) for c in cands)
              + '\n\nReply JSON only: {"id": "<the cheapest served id that delivers, or null>", "reason": "<one short line>"}')
    _meta = plan_admission.resolve_ready_meta_model(config.advisor_model(), prompt)   # the resolver itself must ride a READY provider —
    #                                                                    not be refused (or billed on an expensive model) on a
    #                                                                    capped plan. ready_meta_model makes no LLM call, so
    #                                                                    it never recurses back through this resolver.
    execution_accessors.resolve__resolve_guard().on = True  # the resolver's OWN advisor call must not itself resolve (recursion)
    try:
        with _call_corpus_accessors.resolve_calls_context(intent="spendguard:resolve-servable-model"):
            # sig= (not a hardcoded cap): the OUTPUT budget is this call-class's MEASURED p99, and a truncated reply
            # is retried at double — the reply is a tiny {id, reason} JSON, so the measured budget converges small.
            r = execution_accessors.resolve_call(_meta, prompt, sig="resolve-servable-model",
                              system=_SYS_SERVED_SUBSTITUTE, no_substitution=True)
    except Exception as e:
        if isinstance(e, gate.resolve_deliberate_stop_types()):
            raise                                     # over budget / refused / deadline → halt, never a silent guess
        return requested, None
    finally:
        execution_accessors.resolve__resolve_guard().on = False
    if r.get("error"):
        return requested, None                        # the resolver call failed → honest unserved path (nothing cached)
    try:
        blob = _re.search(r"\{.*\}", r.get("text") or "", _re.S)   # PARSE the JSON envelope; the model decided, not this
        if not blob:
            return requested, None                    # no JSON envelope → the PARSE failed, NOT a verdict of 'no substitute';
            #                                            leave it UNCACHED so the next call re-asks (absence coverage)
        obj = _json.loads(blob.group(0))
    except Exception:
        return requested, None                        # unparseable reply → parse failed, not a negative verdict → never cache a false 'no substitute'
    if not isinstance(obj, dict):
        return requested, None                        # a non-object JSON is not a verdict either → uncached
    pick = obj.get("id")
    reason = (obj.get("reason") or "").strip()
    if rejected_reason:
        reason = f"{reason}; {rejected_reason}".strip("; ")
    if pick and pick not in set(cands):
        return requested, None                        # invalid selection is not a negative verdict; retry later
    if pick:
        # ENFORCE the economic bound (strict + 1.25x cushion = WARN, never block — the substitute still runs). An
        # over-bound or UNPRICED pick is recorded on the reason (so resolved_from carries the cost context) and
        # announced once. The capability match was the model's call; this is the economics guardrail around it.
        _pp = _prices.get(pick)
        if _pp is None:
            reason = (reason + " [substitute UNPRICED — spend captured by reconcile, not estimated]").strip()
            config.warn_once(f"[spendguard] {vendor}: substitute {pick!r} for {requested!r} is UNPRICED — its spend "
                             f"is not estimated; reconcile will capture it.")
        elif _ceiling is not None and _pp > _ceiling:
            reason = (reason + f" [COST UP: rate ${_pp:.2f}/Mtok > bound ${_ceiling:.2f}/Mtok]").strip()
            config.warn_once(f"[spendguard] {vendor}: {requested!r} is no longer served; the best served substitute "
                             f"{pick!r} has a blended rate ${_pp:.2f}/Mtok — ABOVE the ${_ceiling:.2f}/Mtok bound "
                             f"(requested was ${_anchor:.2f}/Mtok). Proceeding (strict+1.25x cushion = warn, not block).")
    # Reached ONLY on a SUCCESSFUL parse: a pick=None HERE is a REAL 'no good substitute' verdict and is cached as such;
    # every parse FAILURE returned above, so a failed call can never be recorded as a negative verdict.
    _models.add_fact(requested, "served_substitute", pick or "", confidence=0.9,
                     source=f"agentic servable-substitute ({_meta}) :: {reason}", verified=False)
    if pick:                                          # announce the substitution ONCE (this branch only runs on the
        import sys as _sysr                           # first, uncached resolution per id) — thereafter resolved_from
        print(f"[spendguard] {vendor} does not serve {requested!r} → resolved to {pick!r} "   # on the result carries it
              f"({reason or 'best served match'}); recorded. Set a served id to skip this.", file=_sysr.stderr)
    return (pick, reason or None) if pick else (requested, None)


# ── E: the MEASURED output-cap registry ───────────────────────────────────────────────────────────────────
# max_tokens is a TERMINATION bound sized from measured need — not a cost control (billing is on tokens
# generated) and never a guess. The probe that motivated this found both reasoning models returning HTTP 200
# with ZERO characters at max_tokens=2000: the reasoning consumed the whole budget and `content` came back
# empty. kimi-k3 needed >= 26,128 and glm-5.2 >= 30,069 against the 2,000 sent. Nobody would have guessed that.
_CAP_FILE = "output_caps.json"
CAP_UNKNOWN = None


def _caps_path():
    return config.HOME / _CAP_FILE


def record_cap(vendor, model, max_output_tokens, method, source=""):
    """Store a measured cap WITH its provenance. `method` says how it was obtained ('probe' · 'vendor-docs' ·
    '/models') and the date is stamped here — a number without those is a guess wearing a registry's clothes."""
    if not max_output_tokens or int(max_output_tokens) <= 0:
        raise ValueError("a cap must be positive: zero or absent is the failure this registry exists to end")
    path = _caps_path()
    try:
        json.loads(path.read_text()) if path.exists() else {}
    except Exception:
        pass
    # THROUGH THE ONE WRITER. This registry holds every MEASURED bound in the system — caps, input limits,
    # discovered effort tiers — each one paid for with real calls. `except: data = {}` then a full rewrite
    # meant a single unreadable byte threw all of them away and they would be silently re-measured.
    entry = {"max_output_tokens": int(max_output_tokens), "method": method, "source": source,
             "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    config.update_json(path, lambda d: d.update({f"{vendor}/{model}": entry}),
                       reason="record-cap", keep_backups=3,
                       quarantine_unparseable=True)   # measured-bounds registry is rebuildable (re-measured): recover a
    #                                                   corrupt file (kept .corrupt) rather than silently dropping this cap
    return entry


# The candidate tiers to PROBE. Not a per-model decision and not a claim about what any model supports —
# just the set of values worth trying, seeded from what providers have themselves told us (z.ai replied
# "must be one of: none, minimal, low, medium, high"; kimi-k3 additionally accepts "auto"). Add to it and
# discovery picks the new value up everywhere; nothing here is keyed to a model id.
CANDIDATE_EFFORTS = ("none", "minimal", "low", "medium", "high", "auto")


def discover_efforts(vendor, model, refresh=False):
    """Which reasoning-effort values does this endpoint ACCEPT? PROBED, recorded, never hardcoded.

    Why probe rather than parse the provider's error text: the enumeration z.ai returns is a gift, but its
    FORMAT is the provider's and will drift, and every provider words it differently. Trying a value and
    seeing whether it is accepted is the same question answered empirically, works for any endpoint, and
    cannot rot into a regex that silently stops matching.

    Nearly free: a rejected parameter is refused before inference, so it bills nothing, and an accepted one
    is a two-token prompt. The result is cached in the caps registry with its provenance, so the probe runs
    once per (vendor, model) rather than once per call."""
    from . import execution_accessors
    # THE STRUCTURAL FACT COMES FIRST, BEFORE ANY CACHE. A provider whose request shape never carries this
    # parameter cannot support it, and that is knowable without probing — so it must also OVERRIDE a stale
    # cached answer. The first version checked the cache first and kept serving anthropic's incorrect
    # "supports everything", recorded by the buggy probe, long after the probe was fixed. A wrong cached
    # capability that outlives its fix is worse than no cache.
    kind = (execution_accessors.PROVIDERS.get(vendor) or {}).get("kind")
    if kind != "openai":
        out = {"accepted": [], "rejected": [], "not_applicable": True, "method": "request-shape",
               "note": f"{vendor} uses the {kind} request shape, which has no reasoning_effort parameter",
               "measured": time.strftime("%Y-%m-%d")}
        _write_efforts(vendor, model, out)     # overwrite whatever was cached, including a wrong answer
        return out
    rec = caps().get(f"{vendor}/{model}") or {}
    if not refresh and rec.get("efforts"):
        return rec["efforts"]
    # FORCE THE API PATH — per-call and THREAD-SAFE. A subscription lane (claude-code / codex) serves the prompt
    # without ever sending the provider's parameters, so a probe routed through a lane comes back clean and discovery
    # concludes the endpoint supports everything. Measured: gpt-5.5 was reported as accepting `minimal` when the codex
    # lane had answered it; the API rejects `minimal` with a 400. Third time in this project a lane has silently
    # invalidated a measurement — capability probes belong on the path whose capability is in question. The probe call
    # below passes metered_only=True (skip the lane, hit the metered API) INSTEAD of mutating the process-global
    # SPENDGUARD_ADVISOR_EXECUTOR env var: that global forced the API path for the WHOLE process, and two concurrent
    # probes raced on it (one's finally-restore clobbering the other's set). metered_only scopes it to this leaf call.
    execution_accessors.resolve__heal_guard().on = True  # do not heal a rejected effort while probing
    ok, rejected, unknown = [], [], []
    try:
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors  # imported at use (this file tags every internal call locally)
        # spendguard's OWN capability probe — tag it META so the tiny accepted-effort call it makes lands in the meta
        # ledger (gate._meta_intent routes spendguard:* there), never workload '(none)'. Without this the probe fired a
        # PAID call with NO intent — the "NO intent → (none)" attribution gap seen on the metered / effort-discovery
        # path (e.g. inside a metered_only run learning luna's accepted effort). The context RESTORES the caller's
        # intent on exit, so the pinned-matrix / metered_only run around it keeps its own tag.
        with _call_corpus_accessors.resolve_calls_context(intent="spendguard:effort-probe"):
            for eff in CANDIDATE_EFFORTS:
                r = execution_accessors.resolve_call(model if ":" in model else f"{vendor}:{model}", "Reply: OK",
                                  max_tokens=16, reasoning=eff, timeout_s=45, no_substitution=True,
                                  metered_only=True)   # SKIP THE LANE → probe the metered API's real capability (see above)
                err = str(r.get("error") or "")
                # A typed rejection is evidence even though an admitted call cannot be retried. Also recognize
                # recorded drops on compatible results, which would otherwise look like acceptance.
                if (r.get("rejected_param") == "reasoning_effort"
                        or "reasoning_effort" in (r.get("dropped") or [])):
                    rejected.append(eff)
                elif not err:
                    ok.append(eff)
                else:
                    # NO PROSE MATCH. This had `elif "effort" in err.lower(): rejected.append(eff)`, deciding
                    # from the wording of an error message that the vendor had rejected this tier. Two ways that
                    # is wrong, both silent: a rejection worded without the word "effort" ("invalid parameter:
                    # reasoning") got filed as unknown, and any unrelated error that happened to mention effort
                    # got filed as a REJECTION — which is a claim about vendor capability, recorded as fact.
                    # The branch above uses the provider's typed `param` field or a recorded drop.
                    # Everything else is genuinely unknown, and unknown is the honest answer.
                    unknown.append(eff)                # transport/other/unattributable: evidence of nothing
    finally:
        execution_accessors.resolve__heal_guard().on = False
    if not ok and not rejected:
        return {}                                  # discovery itself failed: we know nothing, and say so
    out = {"accepted": ok, "rejected": rejected, "unknown": unknown, "method": "probe",
           "measured": time.strftime("%Y-%m-%d")}
    _write_efforts(vendor, model, out)
    return out


from ...store.reference_data import reference_data_accessors as _rda

_rda.set_effort_discovery_resolver(discover_efforts)


def _write_efforts(vendor, model, out):
    path = _caps_path()
    try:
        data = json.loads(path.read_text())
    except Exception:
        data = {}
    data.setdefault(f"{vendor}/{model}", {})["efforts"] = out
    path.parent.mkdir(parents=True, exist_ok=True)
    config.update_json(path, lambda _d: data, quarantine_unparseable=True)   # rebuildable learned-facts registry: recover a corrupt file, never a silent decline


# WHERE EFFORT LIVES, and why there is no record_effort()/effort_policy() here any more.
#
# There were two registries. This module grew `record_effort` + `effort_policy` storing a chosen effort in
# the caps file, while `models.py` — which predates it and whose entire purpose is per-model facts that
# auto-apply — already had add_fact/profile. Nothing ever called the pair: the A/B correctly wrote its
# verdict via models.add_fact(), so the copy here sat dead, one plausible import away from being the place a
# future measurement got written and then never read. Two stores for one fact is worse than either store,
# because the failure is silent in whichever half you did not use.
#
# The split that remains is a real one, along the line between what an endpoint IS and what we CHOOSE:
#     caps registry (here)   MEASURED LIMITS of an endpoint — output_cap, input_limit, which effort tiers it
#                            ACCEPTS. Facts about the vendor, discovered by probing, true regardless of us.
#     models.py facts        WHAT WE SEND — the tier we picked, the tokens param, the cache mode. Decisions,
#                            with provenance, applied at the chokepoint by models.apply_call_params().
#
# discover_efforts() above answers "what does it accept" and belongs here. The A/B's verdict answers "what
# should we send" and belongs in models.py. Do not re-add a policy store to this file.


def record_input_limit(vendor, model, max_chars, method, source="", applies_to="any"):
    """A MEASURED input ceiling, with what it applies to and how it was found.

    Separate from the published context window, which is a different bound: this records a limit the provider
    enforces for its own reasons. Measured on Moonshot by bisection — source-code payloads pass at 15,500
    chars and are refused at 17,000 with "considered high risk", while PROSE of 40,000 chars passes fine. So
    the ceiling is not a size limit and not a content filter but the interaction of the two, which is exactly
    why it has an `applies_to` and why it is recorded rather than remembered."""
    if not max_chars or int(max_chars) <= 0:
        raise ValueError("a limit must be positive: zero or absent is the failure this registry exists to end")
    path = _caps_path()
    try:
        data = json.loads(path.read_text())
    except Exception:
        data = {}
    key = f"{vendor}/{model}"
    rec = data.get(key) or {}
    rec.setdefault("input_limits", {})[applies_to] = {
        "max_chars": int(max_chars), "method": method, "source": source,
        "measured": time.strftime("%Y-%m-%d")}
    data[key] = rec
    path.parent.mkdir(parents=True, exist_ok=True)
    config.update_json(path, lambda _d: data, quarantine_unparseable=True)   # rebuildable learned-facts registry: recover a corrupt file, never a silent decline
    return rec["input_limits"][applies_to]


def input_limit(vendor, model, applies_to="any"):
    """The recorded limit for this kind of payload, or None. None means UNMEASURED, never unlimited."""
    rec = caps().get(f"{vendor}/{model}") or {}
    return (rec.get("input_limits") or {}).get(applies_to)


def caps():
    try:
        return json.loads(_caps_path().read_text())
    except Exception:
        return {}


def class_sig(model, purpose):
    """The ONE way a call-class is identified here, so lookups cannot miss what recording wrote.

    They did. `call()` passed the raw purpose string ("panel:review") to output_cap, which forwards it to
    bulkgate.maxtokens(sig) — but note_response STORES observations under bulkgate.resolve_sig(model, template_id=...),
    a hash. The two never matched, so output_cap's middle rung, "this class's own observed need", never fired
    once: every call silently fell through to the published ceiling or to `unknown`. A measured system whose
    measurement is looked up under the wrong key is indistinguishable from one that never measured anything,
    and it fails quietly in the direction of guessing."""
    import spendguard.manage.admission.admission_accessors as bulkgate
    return bulkgate.resolve_sig(model, template_id=purpose or None)


# output_cap() was REMOVED — the send budget is decided in ONE home now (adapters.output_budget; docs/CANONICAL_CONCERNS.json).
# vendor_call.call routes through it directly, so a vendor-side "size the cap from registry/observed" resolver no longer
# exists to drift from _call_guarded. The measured caps registry (record_cap/caps()) remains for input-limit provenance.


# A GUARD MUST NOT FIRE ON EVIDENCE TOO THIN TO BE EVIDENCE. Both bound-validators refuse a caller's number
# by citing a measurement, so there has to BE one: the first version refused deadline_s=1.0 against a "p95"
# derived from a SINGLE observation, which is not a distribution, it is an anecdote wearing a percentile's
# name. Matches the minimum time_budget already required before it will propose a number.
MIN_BOUND_OBS = 5

DEADLINE_SLACK = 2.0          # measured p99 x this. Slack for TIME, mirroring the cap's p99x1.5 for TOKENS.
DEADLINE_FLOOR_S = 30.0       # never propose a budget so tight that a healthy call cannot finish
# AND NEVER AN UNBOUNDED ONE — the 3h30m run is what this module exists to end. 600 -> 1800 because 600 sat BELOW
# measured p95s and thereby made real classes unservable: `time_budget` clamps its proposal to this ceiling while
# `call()` REFUSES any deadline under the class p95, so for a class measuring p95=1117s the advisor could only ever
# propose 600 and the guard could only ever reject it. Measured 2026-08-29/30: every vendor refused the first file
# of three warden stage reviews with BadBound at deadline_s=600 vs p95=1117 — zero attempts, and it read as a
# transport error. A ceiling below what work demonstrably takes is not bounding a hang, it is bounding the work.
DEADLINE_CEIL_S = 1800.0
# A REASONING model needs TIME to think before it writes. Until a class is MEASURED (>=5 obs), a tight caller default
# would cut it MID-reasoning — the worst spend there is: the provider bills the reasoning tokens, no output comes back,
# and the local ledger records $0 (see bulkgate.note_deadline_cancel). So for an unmeasured REASONING class, floor the
# deadline here so the first calls can finish thinking; the measured p99 (and the deadline-hit `floor` censoring, which
# already pushes the budget UP after a cut) take over as soon as observations land. Override: dispatch... no — this is a
# vendor_call knob: config advisor.reasoning_deadline_floor_s. The TOKEN twin is bulkgate.reasoning_out_estimate (#1).
REASONING_DEADLINE_FLOOR_S = 90.0


def _measured_deadline_bounds(vendor):
    """(floor, ceiling) in seconds for a measured deadline: the active plan lane's own bounds, else the metered ones.
    time_budget (which proposes) and call (which refuses a short deadline) both read this, so they cannot disagree."""
    from . import execution_accessors
    try:
        lane = execution_accessors.resolve__lane_for(vendor)
    except config.ConfigurationReadError:
        raise
    except Exception:
        lane = None
    if not lane:
        return 0.0, DEADLINE_CEIL_S
    return float(execution_accessors.LANE_MIN_TIMEOUT_S), config.lane_deadline_ceiling_s(lane[0])


def time_budget(vendor, model, sig=None, default_s=None, in_chars=None, include_lane_floor=True):
    """(seconds, basis) — how long this (vendor, model[, class]) is ALLOWED to take, sized from measurement.

    THE EXACT TWIN OF output_cap(). A deadline is a termination bound for TIME, and every lesson from the token
    bound transfers unchanged:
      * one global number is always wrong for somebody — measured p90 across four vendors on identical prompts
        ranged 20.6s (openai) to 116.8s (moonshot), and both harnesses had hardcoded 180s for all of them;
      * too LOW destroys the call after you have already paid for the input (deadline_exceeded is 100% waste,
        exactly like truncation), so it is never a cost control;
      * too HIGH means waiting three minutes to learn a vendor is down;
      * a call that HIT the budget measures the budget, not the work, so it is censored from the percentiles
        and sets a floor instead.
    Precedence, measured first: this class on this model -> this model anywhere -> the caller's own number ->
    (None, "unknown"), which the caller must answer for rather than have a guess invented for them."""
    import spendguard.manage.admission.admission_accessors as bulkgate
    # A SUBSCRIPTION LANE IS SLOWER THAN THE METERED PATH the latency was measured on — a CLI cold-start +
    # context injection runs 60-120s where the metered call is ~10s — so a metered-derived budget ABANDONS a
    # live lane call. MEASURED on a real panel: opus/gpt on the Claude Code / Codex lanes hit deadline_exceeded
    # at 40s/60s reviewing a bigger file, while zai's HTTP lane and metered kimi finished. When a lane is ACTIVE
    # for this vendor, floor the deadline at the lane minimum (mirrors adapters' lane subprocess/HTTP floor); the
    # lane is $0, so the extra wait costs latency, not money, and a hung lane is still bounded by the declared
    # lane deadline ceiling (config.lane_deadline_ceiling_s), not the executor's TIMEOUT_S default.
    lane_floor, ceiling = (_measured_deadline_bounds(vendor) if include_lane_floor
                           else (0.0, DEADLINE_CEIL_S))
    for scope, kwargs in (("class", {"sig": sig, "model": model}), ("model", {"model": model})):
        if scope == "class" and not sig:
            continue
        # SIZE IS PASSED DOWN. Latency scales with the payload, so a budget drawn from a population of
        # mixed sizes is wrong at both ends: measured on kimi-k3's review calls, p50 was 38s and p95 289s,
        # and a budget from that mixture killed a 37,453-char file that genuinely needed 547s — losing its
        # review entirely while three other vendors reported on it. bulkgate narrows to comparable payloads
        # when it has enough of them and says which population it used.
        d = bulkgate.resolve_latency(near_chars=in_chars, **kwargs)
        if d and d.get("n", 0) >= 5 and d.get("p99"):
            want = float(d["p99"]) * DEADLINE_SLACK
            if d.get("floor"):
                # Calls already died at this budget: the work is demonstrably slower than anything we
                # completed, so the proposal can never sit below the budget that killed them.
                want = max(want, float(d["floor"]) * DEADLINE_SLACK)
            return max(DEADLINE_FLOOR_S, lane_floor, min(ceiling, want)), f"measured:{scope}(n={d['n']})"
    # #2: no measurement yet — for a REASONING model, floor the deadline so a fresh class isn't cut MID-thought by a
    # tight caller default (the deadline-cancel waste). Only lifts UP (never shortens a generous default); clamped to
    # the ceiling; replaced by the measured p99 as soon as observations land.
    reason_floor = 0.0
    try:
        from ... import models as _m
        if _m.reasons_by_default(model):
            import os as _os
            from ... import config as _cfg
            reason_floor = min(ceiling, float(
                _os.getenv("SPENDGUARD_ADVISOR_REASONING_DEADLINE_FLOOR_S")
                or _cfg._cfg_get("advisor", "reasoning_deadline_floor_s", REASONING_DEADLINE_FLOOR_S)
                or REASONING_DEADLINE_FLOOR_S))
    except Exception:
        reason_floor = 0.0
    if default_s:
        want = max(float(default_s), lane_floor, reason_floor)
        return want, ("reasoning-floor" if reason_floor and want == reason_floor and want > float(default_s) else "caller")
    if lane_floor or reason_floor:
        want = max(lane_floor, reason_floor)
        return want, ("reasoning-floor" if reason_floor and want == reason_floor else "lane-floor")
    return None, "unknown"

def _fan_budget_tracker(budget_usd, n_vendors=None):
    """A CUMULATIVE-spend ceiling for a cross-vendor fan. Each call is already governed per-call by the gate, but a
    hand-rolled pool over call() has no limit on the SUM across the fan — a per-call reasoning blow-up could run to N
    vendors unchecked. The ceiling is the caller's `budget_usd` when given, else config caps.fan_usd, else the
    per-batch cap — a real running limit is always in force (never None on the normal path). Returns (allow, record):
    allow() is checked BEFORE each vendor call (False once the running total reaches the ceiling → that call is
    skipped, not spent), record(r) adds a completed result's cost to the total. Thread-safe for the pool."""
    import threading as _th
    from ... import config as _cfg
    try:
        ceiling = float(budget_usd) if budget_usd is not None else float(_cfg._cfg_get("caps", "fan_usd", None) or _cfg.cap())
    except Exception:
        ceiling = float("inf")                            # a ceiling read must never BREAK a fan — degrade to unbounded, never refuse all
    state, lock = {"spent": 0.0}, _th.Lock()

    def _fan_spend_allow():
        with lock:
            return state["spent"] < ceiling

    def _fan_spend_record(r):
        try:
            with lock:
                state["spent"] += float(getattr(r, "cost", 0) or 0)
        except Exception:
            pass
    return _fan_spend_allow, _fan_spend_record


_BUDGET_BASIS_NAMES = {"reasoning-floor": "reasoning_floor", "lane-floor": "lane_floor", "caller": "fan_default"}


def _ask_fan_member(prompt, vendor, model, *, allow, record, deadline_s, requested_deadline_s, purpose, **call_options):
    """Run one fan member under the running spend ceiling, bounded by its own measured budget.

    `deadline_s` is only the default for a class with no measurement. `requested_deadline_s` is a deadline the END
    caller stated: measurement may lengthen it and never shortens it. With none stated the result says so
    (requested None) and names the budget's own basis, instead of calling the fan's number the caller's."""
    if not allow():                                       # cumulative fan ceiling reached → skip, do not spend
        return Result(GATE_REFUSED, vendor, model, error="fan cumulative budget reached", purpose=purpose,
                      requested_deadline_s=requested_deadline_s)
    budget, basis = time_budget(vendor, model, sig=class_sig(model, purpose), default_s=deadline_s,
                                in_chars=len(prompt or ""))
    budget = max(budget or deadline_s, float(requested_deadline_s or 0.0))
    from . import execution_accessors
    measured = execution_accessors.measured_deadline_context.set(requested_deadline_s is None)
    try:
        r = call(vendor, model, prompt, deadline_s=budget, purpose=purpose, **call_options)
    finally:
        execution_accessors.measured_deadline_context.reset(measured)
    r.requested_deadline_s = requested_deadline_s
    if r.deadline_basis == "caller_timeout" and budget != requested_deadline_s:
        r.deadline_basis = _BUDGET_BASIS_NAMES.get(basis, "measured_latency")
    record(r)
    return r


def fan_out(vendors, prompt, *, deadline_s, purpose="", system=None, schema=None, max_tokens=None,
            no_metered_fallback=False, budget_usd=None, requested_deadline_s=None):
    """Ask N vendors the same question. Returns {"results": [...], "ok": [...], "failed": [...], "n": N,
    "n_ok": k, "complete": k == N, "run_id": ...}.

    `complete` is the whole point. The harness that started this reported "45 findings from 4 reviewers" when
    zero of the four had answered, because the merge step read absence as success. A caller must branch on
    `complete` — and `consensus()` below refuses outright rather than trusting them to remember.

    `budget_usd` (or the config fan ceiling) bounds the CUMULATIVE spend across the fan: each call is gate-governed
    per-call, and this is the running limit on their sum so one vendor's reasoning blow-up cannot run to N unchecked."""
    # CONCURRENT, not sequential. This was a list comprehension, so a four-vendor panel cost the SUM of four
    # latencies rather than the slowest one — measured p90s of 20.6 + 116.8 + 24.0 + 180.0s means a review
    # panel took over five minutes to do twenty seconds of parallel work, and the slowest vendor set the pace
    # for every question asked. Each vendor gets its own MEASURED budget: one global deadline is generous for
    # the fast vendor and marginal for the slow one at the same time.
    allow, record = _fan_budget_tracker(budget_usd)

    _one = functools.partial(_ask_fan_member, prompt, allow=allow, record=record, deadline_s=deadline_s,
                             requested_deadline_s=requested_deadline_s, purpose=purpose, system=system,
                             schema=schema, max_tokens=max_tokens, no_metered_fallback=no_metered_fallback)

    from spendguard.store.configuration import new_package_exit_bounded_executor
    with new_package_exit_bounded_executor(max_workers=max(1, len(vendors))) as pool:
        futs = {pool.submit(contextvars.copy_context().run, _one, v, m): (v, m) for v, m in vendors}
        results = []
        for fut in cf.as_completed(futs):
            try:
                results.append(fut.result())
            except Exception as e:                     # a thread that died is a FAILED vendor, not a missing one
                import spendguard.manage.admission.admission_accessors as gate
                if gate.resolve_is_deliberate_stop(e):
                    raise
                v, m = futs[fut]
                results.append(Result(TRANSPORT_ERROR, v, m, error=f"{type(e).__name__}: {e}", purpose=purpose))
    ok = [r for r in results if r.ok]
    return {"results": results, "ok": ok, "failed": [r for r in results if not r.ok],
            "n": len(results), "n_ok": len(ok), "complete": len(ok) == len(results) and bool(results),
            "run_id": run_id()}


def first_ok(vendors, prompt, *, deadline_s, need=1, purpose="", system=None, schema=None, max_tokens=None,
             no_metered_fallback=False, budget_usd=None, wait_for_inflight=False, requested_deadline_s=None):
    """Ask all vendors at once; return as soon as `need` of them have ANSWERED. For timeliness, not agreement.

    fan_out waits for everybody, so its latency is the SLOWEST vendor's — and one vendor timing out at 180s
    makes every question take 180s no matter how fast the other three were. When the job only needs an answer
    (a classification, an extraction), waiting on the straggler buys nothing. Measured: z.ai exceeded a 180s
    deadline on 9 of 40 calls while openai answered the same prompts with a p90 of 20.6s.

    Returns the same dict shape as fan_out plus `waited_for`, and `complete` still means need was MET — a
    caller that reads absence as success is the failure the whole module exists to prevent. Stragglers keep
    running to completion in the background so their latency and usage are still recorded: abandoning a call
    you already paid for teaches the estimator nothing."""
    got, results = [], []
    allow, record = _fan_budget_tracker(budget_usd)

    _one = functools.partial(_ask_fan_member, prompt, allow=allow, record=record, deadline_s=deadline_s,
                             requested_deadline_s=requested_deadline_s, purpose=purpose, system=system,
                             schema=schema, max_tokens=max_tokens, no_metered_fallback=no_metered_fallback)

    from spendguard.store.configuration import new_package_exit_bounded_executor
    pool = new_package_exit_bounded_executor(max_workers=max(1, len(vendors)))
    futs = {pool.submit(contextvars.copy_context().run, _one, v, m): (v, m) for v, m in vendors}
    t0 = time.monotonic()
    try:
        for fut in cf.as_completed(futs, timeout=deadline_s):
            try:
                r = fut.result()
            except Exception as e:
                import spendguard.manage.admission.admission_accessors as gate
                if gate.resolve_is_deliberate_stop(e):
                    raise
                v, m = futs[fut]
                r = Result(TRANSPORT_ERROR, v, m, error=f"{type(e).__name__}: {e}", purpose=purpose)
            results.append(r)
            if r.ok:
                got.append(r)
                if len(got) >= max(1, int(need)) and not wait_for_inflight:
                    break
    except cf.TimeoutError:
        pass
    finally:
        # An authorized outer scope must stay installed until queued dispatches finish.
        # Waiting drains paid work; it never cancels a request.
        pool.shutdown(wait=wait_for_inflight)
        if wait_for_inflight:
            import spendguard.manage.admission.admission_accessors as gate
            for future in futs:
                try:
                    outcome = future.result()
                except gate.resolve_deliberate_stop_types():
                    raise
                except Exception:
                    continue
                if outcome.kind == GATE_REFUSED:
                    raise _admission_refusal_errors.SpendGateRefused(outcome.error)
    return {"results": results, "ok": got, "failed": [r for r in results if not r.ok],
            "n": len(vendors), "n_ok": len(got), "need": int(need),
            "complete": len(got) >= max(1, int(need)),
            "waited_for": round(time.monotonic() - t0, 1), "run_id": run_id()}


def consensus(fan, require=None):
    """The ok results, ONLY if enough vendors answered in THIS run. Raises otherwise — because the failure
    being prevented is a report that says N-of-N when it had k. `require` defaults to all of them."""
    need = (fan.get("need") or len(fan["results"])) if require is None else int(require)
    if fan["n_ok"] < need:
        raise NotOk(
            "%d of %d vendors answered in run %s — refusing to report a %d-vendor result. Failures: %s"
            % (fan["n_ok"], fan["n"], fan["run_id"], need,
               ", ".join(f"{r.vendor}/{r.model}={r.kind}" for r in fan["failed"]) or "none"))
    return fan["ok"]


from . import execution_accessors as _execution_accessors

_execution_accessors.set__classify_resolver(lambda *a, **k: _classify(*a, **k))
_execution_accessors.set_caps_resolver(lambda *a, **k: caps(*a, **k))
_execution_accessors.set_closest_served_resolver(lambda *a, **k: closest_served(*a, **k))
_execution_accessors.set_consensus_resolver(lambda *a, **k: consensus(*a, **k))
_execution_accessors.set_fan_out_resolver(lambda *a, **k: fan_out(*a, **k))
_execution_accessors.set_first_ok_resolver(lambda *a, **k: first_ok(*a, **k))
_execution_accessors.set_list_models_resolver(lambda *a, **k: list_models(*a, **k))
_execution_accessors.set_served_check_resolver(lambda *a, **k: served_check(*a, **k))
def parse_model_request_specs(vendors):
    """Accept ["vendor:model", ...] or [("vendor","model"), ...]; return [(vendor, model)]. A model id may itself
    contain ':' (some providers namespace) — only the FIRST ':' splits vendor from model."""
    out = []
    for v in vendors:
        if isinstance(v, (tuple, list)):
            if len(v) != 2:
                raise ValueError(f"vendor spec {v!r} must be (vendor, model)")
            out.append((str(v[0]).strip(), str(v[1]).strip()))
        elif isinstance(v, str) and ":" in v:
            vendor, model = v.split(":", 1)
            out.append((vendor.strip(), model.strip()))
        else:
            raise ValueError(f"vendor spec {v!r} must be 'vendor:model' or (vendor, model)")
    if not out:
        raise ValueError("ask() needs at least one vendor — pass vendors=['vendor:model', ...] or set a default "
                         "panel in config `ask.default_vendors` (env SPENDGUARD_ASK_DEFAULT_VENDORS)")
    return out


_execution_accessors.set_parse_model_request_specs_resolver(parse_model_request_specs)
request_successor = resolve_request_successor
_execution_accessors.set_request_successor_resolver(lambda *a, **k: resolve_request_successor(*a, **k))


def _refuse_shed_vendor_fallback(shed_metered, vendor, model):
    if shed_metered:
        from . import execution_accessors
        lane = execution_accessors.resolve__LANES().get(vendor, (None, None))[0]
        execution_accessors.resolve_lane_metering_refusal(lane, "lane admission shed", model)




LANE_REFUSAL_CHARS_PER_ESTIMATED_TOKEN = 4.0


LANE_REFUSAL_ERROR_INLINE_BYTES_DEFAULT = 1024
LANE_REFUSAL_EVIDENCE_JSON_MARKER = "[spendguard evidence: JSON string] "


def _lane_refusal_error_detail(error):
    """Keep short errors inline and retain oversized evidence as a verified compressed copy."""
    from pathlib import Path
    import zlib
    from spendguard.store.configuration import publish_verified_gzip_segment

    text = str(error)
    try:
        payload = text.encode("utf-8")
    except UnicodeEncodeError:
        payload = None
    if payload is None or text.startswith(LANE_REFUSAL_EVIDENCE_JSON_MARKER):
        # A marked JSON string distinguishes actual surrogates from literal backslash escapes.
        text = LANE_REFUSAL_EVIDENCE_JSON_MARKER + json.dumps(text, ensure_ascii=True)
        payload = text.encode("utf-8")
    limit = max(0, int(config._cfg_get("advisor", "lane_refusal_error_inline_bytes",
                                       LANE_REFUSAL_ERROR_INLINE_BYTES_DEFAULT)))
    if len(payload) <= limit:
        return text
    digest = hashlib.sha256(payload).hexdigest()
    destination = Path(config.HOME) / "lane-refusal-oversized" / (digest + ".txt.gz")
    try:
        publish_verified_gzip_segment(destination, payload)
    except (OSError, EOFError, zlib.error) as exc:
        failure = str(exc).encode("utf-8", errors="backslashreplace").decode("utf-8")
        return f"{text} [full error copy failed: {failure}; sha256={digest}]"
    preview = payload[:limit].decode("utf-8", errors="ignore")
    return f"{preview} [full error sha256={digest}; copy={destination}]"


def _record_lane_metering_transition(lane_name, refusal_reason, model=None, allow_metered=False, *,
                                    prompt_chars=None, lane_window_chars=None, lane_error=None, causes=None, intent=None,
                                    attempt_recorded=False, retry_after=None, recovery_detail=None):
    """Record and decide every transition from a lane to the metered provider."""
    from spendguard.manage.admission import LaneUnavailableRefusal
    from spendguard.manage.admission.spend_refusal_error import LaneRetryableRefusal
    from spendguard.store.reference_data import LANE_REPROBE_COMMAND, lane_spec
    from spendguard.analyze.measurement import record_decision
    from spendguard.store.call_corpus import call_corpus_accessors

    spec = lane_spec(lane_name) or {}
    if refusal_reason == "too-big":
        fix = "select a lane model with a large enough window via advisor.lane_models or split the item"
    elif refusal_reason in {"model marked unserved", "model marked unserved and no substitute"}:
        fix = LANE_REPROBE_COMMAND
    elif refusal_reason == "miss:auth":
        fix = spec.get("relogin_cmd") or spec.get("login") or "check lane authentication"
    elif refusal_reason == "strict schema requires metered dispatch":
        fix = ("routing decision: allow metered dispatch or use the lane with local validation; "
               "for eval_job, pass an approved_eval_billed_usd ceiling")
    elif refusal_reason == "generation knobs require metered dispatch":
        fix = "routing decision: allow metered dispatch or remove generation knobs unsupported by the lane"
    elif refusal_reason == "lane admission shed":
        fix = "admission capacity unavailable: retry later or allow metered dispatch"
    elif refusal_reason == "not-eligible: image calls are not supported by subscription lanes":
        fix = "allow metered service for this call or remove the image"
    elif refusal_reason == "not-eligible: provider has no configured subscription lane":
        fix = "choose a provider with a subscription lane or allow metered service"
    elif refusal_reason.partition(":")[0] == "ambient-api":
        fix = "enable the provider's subscription lane in the executor or allow metered service"
    elif refusal_reason == "miss:empty":
        fix = "retry the lane or allow metered service after an empty response"
    elif refusal_reason == "miss:shape_miss":
        fix = "adjust the requested output shape or allow metered service"
    elif refusal_reason in {"miss", "not-eligible"}:
        fix = "choose an eligible subscription lane or allow metered service"
    elif refusal_reason in {"cooling", "miss:quota", "miss:rate_limit", "miss:rate_limited", "miss:transient"}:
        from spendguard.manage.token_operations import cool_until, lane_key, lane_model_key
        raw_model = model.split(":", 1)[-1] if model else model
        until = max(cool_until(lane_key(lane_name)),
                    cool_until(lane_model_key(lane_name, raw_model)) if raw_model else 0)
        if until:
            from datetime import datetime, timezone
            fix = f"retry after cooldown clears at {datetime.fromtimestamp(until, timezone.utc).isoformat()}"
        else:
            fix = "retry when the cooldown or quota window clears (reset time unavailable)"
    elif refusal_reason == "miss:deadline_expired":
        fix = "increase the caller deadline or retry with a smaller request"
    elif refusal_reason == "miss:model_not_served":
        fix = LANE_REPROBE_COMMAND
    elif refusal_reason == "miss:payload_too_large":
        fix = "reduce the request size or select a model with a larger window"
    else:
        fix = "run: spendguard reliability --run --remediate"
    if isinstance(fix, (tuple, list)):
        fix = " ".join(fix)
    size = ""
    if refusal_reason == "too-big":
        from spendguard.store.reference_data import model_record

        record = model_record(model) or {}
        window = (record.get("context_window") or {}).get("value")
        window_text = f"model {model} window {window} tokens" if window is not None else f"window unknown for model {model}"
        estimated_tokens = round(prompt_chars / LANE_REFUSAL_CHARS_PER_ESTIMATED_TOKEN)
        size = f" (prompt {prompt_chars} chars, ~{estimated_tokens} estimated tokens; {window_text}; lane limit {lane_window_chars} chars)" if lane_window_chars is not None else f" (prompt {prompt_chars} chars, ~{estimated_tokens} estimated tokens; {window_text})"
    error_detail = ""
    if lane_error:
        error_detail = f"; error: {_lane_refusal_error_detail(lane_error)}"
    cause_detail = "".join(f"; {cause['reason']}; fix: inspect the reported observation and retry"
                           for cause in (causes or []))
    why = f"lane: {lane_name}; {refusal_reason}{size}{error_detail}; fix: {fix}{cause_detail}"
    requested_model = model.split(":", 1)[-1] if model else model
    routing_decision = refusal_reason in {"strict schema requires metered dispatch",
                                          "generation knobs require metered dispatch"}
    record_decision(intent=intent or (call_corpus_accessors.resolve_calls_current() or {}).get("intent"),
                          requested_model=requested_model, chosen_model=model,
                          counterfactual_usd=None, actual_usd=None, saved_usd=0,
                          basis=("routing_decision" if routing_decision else
                                 "lane_metered_fallback" if allow_metered else
                                 "lane_failure_refusal" if attempt_recorded else "lane_refusal"), why=why)
    if not allow_metered:
        refusal_error = (f"; error: {lane_error}; error fix: inspect the executor error and retry the lane"
                         if lane_error else "")
        additional_causes = list(causes or [])
        refusal_type = (LaneRetryableRefusal if refusal_reason in {"miss:rate_limited", "miss:transient"}
                        else LaneUnavailableRefusal)
        recovery_text = f"; {recovery_detail}" if recovery_detail else ""
        refusal = refusal_type(
            f"{lane_name} cannot serve {model}: {refusal_reason}{size}; fix: {fix}{refusal_error}{cause_detail}{recovery_text}")
        refusal.lane, refusal.model, refusal.reason, refusal.fix = lane_name, model, refusal_reason, fix
        refusal.lane_error = lane_error
        refusal.retry_after = retry_after
        refusal.causes = [{"kind": "failure", "source": "lane_refusal", "reason": refusal_reason,
                           "exception_type": None, "exception_message": None}]
        if lane_error:
            refusal.causes.append({"kind": "failure", "source": "lane_executor", "reason": str(lane_error),
                                   "exception_type": None, "exception_message": None})
        refusal.causes.extend(additional_causes)
        raise refusal
