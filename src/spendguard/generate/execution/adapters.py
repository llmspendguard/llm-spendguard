"""Provider adapters for the `compare` harness.

Most providers expose an OpenAI-compatible API, so adding one is a single registry entry
(name, base_url, key env, model prefixes). Anthropic uses its own SDK. Add more at runtime
with register_provider(...). Calls go through the openai/anthropic SDKs, so the spend gate
already meters + budgets them.
"""
import os
import spendguard.manage.admission.spend_refusal_error as _admission_refusal_errors
import time
import json
import threading
import functools
import contextlib
import contextvars
import sys
from http import HTTPStatus
from ... import config, pricing
from spendguard.store.reference_data import reference_data_accessors as _reference_data_accessors

from .execution_accessors import (  # noqa: F401  (public home re-exports include constants unused internally)
    LANE_MIN_TIMEOUT_S, MAX_TOKEN_CEILING, PROVIDERS, SCHEMA_STRICT,
    SPENDGUARD_IMPORT_NAME, TOKEN_FLOOR,
    applied_deadline_context as _applied_deadline_context,
)
from .schema import (  # noqa: F401  (compatibility re-exports remain public from adapters)
    SchemaNotStrictExpressible,
    SCHEMA_JSON_OBJECT,
    strict_enum_total,
    strict_map_violation,
    json_schema_request,
    schema_request_choice,
    schema_capability,
    _openai_strict,
    structured_reply,
    _schema_kind,
)
from .vendor_call import anthropic_message_reply
SDK_CONTRACT_UNAVAILABLE_REASON = "provider SDK generation contract unavailable; requested knobs were not sent"


def refuse_non_chat_catalog_kind(model):
    """Use the request resolver's kind contract before chat dispatch."""
    if model is None:
        return
    from .vendor_call import resolve_request_successor
    decision = {}
    try:
        provider = provider_for(model)
    except ValueError:
        return
    resolve_request_successor(provider, model, decision, kind="chat", validate_kind_only=True)
    if decision.get("error"):
        raise ValueError(decision["error"])


def generation_support_details(provider, model):
    """The subset of GEN_KNOBS (temperature, top_p, seed) that `provider`/`model`'s METERED API actually honors — the
    SSOT that maps the caller's ONE standardized determinism surface onto each vendor's real capability, so the same
    `adapters.call(..., measurement=True, temperature=0, seed=…)` is correct across providers and a knob the vendor
    cannot take is RECORDED as dropped, never a silent 400 and never silently ignored. A FACT about the vendor API
    (like schema_capability), not a judgement:
      • `seed` is an OpenAI (the real 'openai' provider) parameter; anthropic and the other OpenAI-compatible vendors
        (gemini/zai/moonshot/deepseek) have no seed field, so seed is unsupported there.
      • `temperature`/`top_p` are sampling knobs a REASONING model rejects or constrains (OpenAI 400s 'temperature
        does not support 0 with this model'; anthropic ties temperature to the thinking budget), so they are dropped
        for a reasoning model (reasons_by_default) and determinism there rests on seed where the vendor has it.
    Returns ``(supported, unavailable_reason)``; the caller records both any dropped knobs and why the installed
    SDK contract could not be inspected.  The reason is None when the contract was inspectable."""
    from ... import models as _gm
    support = set()
    if not _gm.reasons_by_default(model):                 # non-reasoning: sampling knobs are honored
        support |= {"temperature", "top_p"}
    if provider == "openai":                              # seed is OpenAI-only (compat/anthropic have no seed param)
        support.add("seed")
    unavailable_reason = None
    if provider == "anthropic":
        # The SDK's stream surface is narrower than messages.create in some releases.  In particular, 1.15.0
        # rejects sampling knobs in Python before opening a request.  The gate wrapper preserves __wrapped__, so
        # inspect.signature follows through to the installed SDK's real contract.  Intersecting with that contract
        # keeps this version-independent and records unsupported requested knobs through gen_params_dropped.
        try:
            import inspect
            import anthropic
            stream_parameters = inspect.signature(anthropic.resources.messages.Messages.stream).parameters
            support &= set(stream_parameters)
        except (ImportError, AttributeError, TypeError, ValueError):
            support.clear()                               # cannot prove the SDK accepts a knob → never send it
            unavailable_reason = SDK_CONTRACT_UNAVAILABLE_REASON
    # SUBTRACT knobs the vendor has TOLD us it does not honor — a measured 400 like '`temperature` is deprecated for
    # this model' recorded as a model fact (models.mark_gen_unsupported), so the SSOT reflects REALITY instead of an
    # assumption and NEVER advertises a knob that 400s. Claude 5 (e.g. claude-haiku-5-5) deprecated BOTH temperature
    # and top_p (measured 2026-10-09); the 400 path self-records any future model the same way.
    try:
        support -= _gm.unsupported_gen_knobs(model)
    except Exception:
        pass
    return support, unavailable_reason


def generation_support(provider, model):
    """Backward-compatible supported-knob view; observability is consumed by the metered call boundary."""
    return generation_support_details(provider, model)[0]


from .lane_health import (  # noqa: F401  (compatibility re-exports remain public from adapters)
    _raise_no_metered_fallback_refusal,
    _pool_cooldown_s, _max_quota_cool_s,
    _lane_cooling, _lane_cool,
    _lane_model_cooling, _lane_model_cool,
    _lane_note_ok, _lane_too_big, _learn_from_fallback, check_lane_consumed_whole_prompt,
    lane_carries_prompt, refuse_uncarriable_lane_prompt,
    _LaneAnnounceThrottle, _lane_announce,
    _surface_lane_down, _lane_chatter, _surface_lane_auth,
    _authoritative_lane_auth_status, _surface_confirmed_lane_logout,
)
from .providers import (  # noqa: F401  (compatibility re-exports remain public from adapters)
    provider_for, register_provider, llm_capability_import_names, provider_base_model,
    safe_input_chars, _oai_compat_client, _sdk_client_max_retries, _sdk_timeout_cls, _http_timeout,
    CONNECT_TIMEOUT_S, deadline_for, metered_served_request, metered_fallback_id, _served_dated_id, _is_dated_variant,
    _split_gemini_reasoning, _compose_gemini_reasoning, _GEMINI_REASONING_TIERS,
    was_substituted, served_by, panel_providers, _cacheable_system,
)

CLAUDE_PROGRAM_DEFAULT_OUTPUT_TOKENS = 64_000
CLAUDE_PROGRAM_OUTPUT_CEILING_ENV = "CLAUDE_CODE_MAX_OUTPUT_TOKENS"


def claude_plan_child_env(executable, model):
    """Give only this Claude child a published ceiling, never below its observed program default."""
    env = config.lane_exec_env(executable)
    ceiling = pricing.max_output_tokens(model)
    env.pop(CLAUDE_PROGRAM_OUTPUT_CEILING_ENV, None)
    if ceiling is not None and ceiling >= CLAUDE_PROGRAM_DEFAULT_OUTPUT_TOKENS:
        env[CLAUDE_PROGRAM_OUTPUT_CEILING_ENV] = str(ceiling)
    return env


def claude_plan_stream_result(stdout):
    """Keep the final result record and detect distinct text-bearing assistant messages before it."""
    from spendguard.platform import iter_jsonl_records

    records = list(iter_jsonl_records(stdout.strip()))
    result = json.loads(records[-1])
    if not isinstance(result, dict):
        raise ValueError("Claude result record is not an object")
    message_ids = set()
    for record in records[:-1]:
        event = json.loads(record)
        if not isinstance(event, dict) or event.get("type") != "assistant":
            continue
        message = event.get("message") or {}
        if isinstance(message, dict) and message.get("id") and any(
                isinstance(part, dict) and part.get("type") == "text" and part.get("text")
                for part in message.get("content") or ()):
            message_ids.add(message["id"])
    return result, len(message_ids) > 1


def claude_plan_finish_reason_fields(result, split):
    """Mark a split as cut off even when streamed assistant stop reasons are null."""
    reason = "max_tokens" if split else (result.get("stop_reason") or result.get("finish_reason"))
    return {"finish_reason": reason} if reason else {}

LANE_MIN_REMAINING_TIMEOUT_S = 0.001
_LANE_INFLIGHT_LOCK = threading.Lock()
_LANE_INFLIGHT_COUNTS = {}


def _adapter_lane_quota_cost():
    """Load lane quota helpers only when a provider call uses them."""
    from spendguard.analyze.treasury import lane_quota_cost
    return lane_quota_cost


def _applied_deadline_fields(state):
    """Build the same public deadline fields for results and lane refusals."""
    fields = {"applied_deadline_s": state["seconds"], "deadline_basis": state["basis"],
              "requested_deadline_s": state.get("requested_seconds"),
              "deadline_attempts": [dict(attempt) for attempt in state["attempts"]]}
    if state.get("ceiling_s") is not None:
        fields["deadline_ceiling_s"] = state["ceiling_s"]
    return fields


def _selected_lane_deadline_s(state):
    """The deadline a selected lane resolved for this call, or None while no lane has been selected."""
    return state["seconds"] if state is not None and state["lane_selected"] else None


def _lane_deadline_limit(lane_name, lane_mod, timeout_s, state):
    """(seconds, basis) — the most one lane call may be given. This is the one place that limit is decided.

    A timeout the caller stated is limited by the route's declared ceiling. A caller that stated none waits no longer
    than the executor's own default, however long the measured or sized budget is."""
    ceiling = config.lane_deadline_ceiling_s(lane_name)
    if timeout_s is not None and (state["caller_stated"] if state is not None
                                  else not _execution_accessors.measured_deadline_context.get()):
        return ceiling, "lane_ceiling_clamped"
    default = getattr(lane_mod, "TIMEOUT_S", None) or config.lane_default_timeout_s(lane_name)
    return min(ceiling, float(default)), "lane_cap_clamped"


@contextlib.contextmanager
def _record_deadline_attempt(kind, target, timeout):
    state = _applied_deadline_context.get()
    started = time.monotonic()
    attempt = {kind: target, "timeout_s": timeout, "elapsed_s": 0.0}
    if state is not None:
        state["attempts"].append(attempt)
    try:
        yield
    finally:
        attempt["elapsed_s"] = time.monotonic() - started


@contextlib.contextmanager
def _lane_attempt_inflight(lane):
    """Count overlapping attempts in this process; release even on deliberate stops."""
    with _LANE_INFLIGHT_LOCK:
        _LANE_INFLIGHT_COUNTS[lane] = _LANE_INFLIGHT_COUNTS.get(lane, 0) + 1
    def current_count():
        with _LANE_INFLIGHT_LOCK:
            return _LANE_INFLIGHT_COUNTS.get(lane, 0)
    try:
        yield current_count
    finally:
        with _LANE_INFLIGHT_LOCK:
            remaining = _LANE_INFLIGHT_COUNTS[lane] - 1
            if remaining:
                _LANE_INFLIGHT_COUNTS[lane] = remaining
            else:
                del _LANE_INFLIGHT_COUNTS[lane]


def _adapter_provider_already_admitted():
    admission = _execution_accessors.bulk_fan_admission_context.get()
    return bool(admission is not None and len(admission) > 2
                and admission[2].task_admitted_at is not None)


def _adapter_healing_refused_after_admission(error):
    from spendguard.manage.admission.billed_ceiling_scope import acceptance_single_send_active
    from ...manage.admission.admission_accessors import resolve_provider_error_usage as provider_error_usage
    if acceptance_single_send_active() or provider_error_usage(error) is not None:
        return True
    return (_adapter_provider_already_admitted()
            and (getattr(error, "status_code", None) == HTTPStatus.TOO_MANY_REQUESTS
                 or not _execution_accessors.provider_definitely_not_executed(error)))


def _executor():
    v = os.environ.get("SPENDGUARD_ADVISOR_EXECUTOR")
    if v:
        return v.strip().lower()
    return str(config._cfg_get("advisor", "executor", "api")).lower()


# ── subscription lanes (executor=pool uses both; each serves ONLY its own provider's prompts) ──
# A lane failure (window exhausted, CLI missing, parse mismatch) puts THAT lane on an in-process
# cooldown so a burst of meta prompts doesn't hammer a dead lane — during cooldown calls go straight
# to the caged API. Provider-respecting on purpose: a claude-model prompt never silently runs on the
# ChatGPT plan (or vice versa) — the recorded model must be the model that answered.
from ... import lane_registry
_LANES = lane_registry.provider_lane_map()   # {provider: (lane, exec_module_name)} — DERIVED from the ONE lane
#                                              registry (add a lane THERE, not here); the name is imported in _lane_for.
from ... import resource_state   # AXIS-1 of the resource_state migration: cooldowns now live in the unified store
_sub_guard = threading.local()   # one-hop lane-substitution guard: while a substitute call is in flight (proactive OR
                                 # reactive), no nested substitution — a substitute failing does not chain to a third.
_resolve_guard = threading.local()  # while the agentic model-RESOLVER's own advisor call is in flight, dispatch does
                                    # not re-resolve — the resolver picks an id, it must not be resolved again (recursion).
_heal_guard = threading.local()     # while discover_efforts is PROBING which reasoning tiers an endpoint accepts, the
                                    # rung must DROP a rejected effort (so discovery sees it as rejected), NOT heal it —
                                    # else the probe self-heals, looks accepted, and discovery learns the opposite.
_route_guard = threading.local()    # while a call is inside a routed durable RECORD (advisor.route_through_queue), a
                                    # nested call (a substitution / fallback) is NOT re-recorded — one durable row per
                                    # logical call, no double-record and no loop.
_lane_echoed = set()             # lanes already announced this run — echo "a plan is serving these prompts" ONCE per
                                 # lane so the user KNOWS their work rode a subscription (not once per call = spam).


def _lane_for(prov, executor=None, include_cooling=False):
    """(lane_name, exec_module) if the configured executor covers this provider's prompts, else None.
    `pool` enables every provider's lane; a single-lane setting enables only its own provider."""
    ex = executor.strip().lower() if executor is not None else _executor()
    lane, mod = _LANES.get(prov, (None, None))
    enabled = lane is not None and ex in ("pool", lane)
    if _exact_lane_state_gates(enabled=enabled, marked_unserved=None,
                               model_cooling=None)["executor-disabled"]["status"] == "fail":
        return None
    if not include_cooling and _exact_lane_state_gates(lane_cooling=_lane_cooling(lane))["lane-cooling"]["status"] == "fail":
        return None
    import importlib
    try:
        return lane, importlib.import_module(f".{mod}", __package__)
    except config.ConfigurationReadError:
        raise
    except Exception:
        return None




GEN_KNOBS = ("temperature", "top_p", "seed")   # the caller-facing STANDARDIZED determinism surface (measurement-only)


def _generation_config_defaults():
    """The persistent GLOBAL generation knobs from the `generation` config section (temperature/top_p/seed) — the
    lowest-precedence default under a scoped `with adapters.generation(...)` and an explicit per-call arg. Empty when
    unset. A deliberate operator choice (it forces EVERY call metered — a $0 lane has no knob channel), so it is
    honored as an explicit opt-in, not the stray-per-call case the measurement guard refuses."""
    out = {}
    for k in GEN_KNOBS:
        v = config._cfg_get("generation", k, None)
        if v is not None:
            out[k] = v
    return out


@contextlib.contextmanager
def generation(temperature=None, top_p=None, seed=None):
    """Scope determinism knobs over EVERY nested adapters.call — the 'set it once for a bakeoff / a whole chat session'
    surface, broader than a per-call arg. A DELIBERATE operator opt-in: calls inside honor the knobs WITHOUT needing
    per-call measurement=True (unlike a stray per-call kwarg, which is refused), FORCE the metered API (a $0 lane has
    no temperature/seed channel), and stamp gen_params on every result. Precedence: an explicit per-call knob still
    wins; this sits above the `generation` config global. Nests (merges over an outer scope) and restores on exit.

        with adapters.generation(temperature=0, seed=20261008):
            bakeoff("vocab-ab", candidates=[...], run=True)   # every arm's call is deterministic + metered
    """
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    prev = (_call_corpus_accessors.resolve_calls_current() or {}).get("gen_params")
    merged = dict(prev or {})
    for k, v in (("temperature", temperature), ("top_p", top_p), ("seed", seed)):
        if v is not None:
            merged[k] = v
    _call_corpus_accessors.resolve_calls_set_context(gen_params=merged)
    try:
        yield
    finally:
        c = dict(_call_corpus_accessors.resolve_calls_current() or {})
        if prev is None:
            c.pop("gen_params", None)
        else:
            c["gen_params"] = prev
        _call_corpus_accessors._local.ctx = c


# DEFAULT: no cap. `max_tokens=512` sat here (now REMOVED) and quietly capped every caller who did not name a
# number — including callers that deliberately pass none precisely so the measured budget applies. _call_guarded
# resolves None on the OUTPUT axis: the 32k floor (TOKEN_FLOOR), RAISED — never lowered — by the call-class's own
# measured history (autotune `recommend`). That is the mechanism this package built for exactly this, and which a
# default of 512 skipped entirely. (None of this concerns the INPUT: input is bounded separately by the window.)
#
# A cap was never cost control: you are billed for the tokens GENERATED, so a low cap saves nothing and
# instead truncates the answer — and a truncated JSON body reads downstream as "no findings" rather than
# "no answer". That is the whole recurring failure. The number now comes from measurement or from the
# caller, never from a literal nobody chose.
def _book_substitution(r):
    """Book a SUBSTITUTION as ONE record that serves BOTH pillars — the value proof AND the learner's evidence.

    The baseline is r['substituted_from'] (the model the caller WOULD have run), priced at the tokens ACTUALLY
    used; the chosen model is what ran. A per-decision row (intent, requested→chosen model+effort, counterfactual $,
    actual $, saved $) is recorded for EVERY substitution — best-value OR the utilisation bandit. A metered→cheaper
    swap also books a guarded saving on the THIRD axis; a $0 plan-lane swap books NO saving and saved_usd stays 0
    (that avoided $ is the EST-VALUE axis — guard.record_saving refuses 'plan'/double-counting), but the decision
    is still recorded with counterfactual_usd so the plan-served value is visible. Best-effort; never raises."""
    try:
        if not isinstance(r, dict) or not r.get("substituted_from"):
            return
        requested = r.get("substituted_from")            # the model the caller would have run (the honest baseline)
        cost = r.get("cost")
        if cost is None:                                 # errored/refused → nothing ran, nothing to book
            return
        from ... import pricing, guard
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
        actual = float(cost or 0.0)
        try:
            base = (None if r.get("in_tok") is None or r.get("out_tok") is None
                    or r.get("token_usage_complete") == 0 else
                    pricing.realtime_cost(requested, int(r["in_tok"]), int(r["out_tok"])))
        except Exception:
            base = None                                  # unpriced/unknown baseline is not a measured zero
        # saved_usd counts ONLY a metered→cheaper-metered swap — the same amount that goes to the savings ledger,
        # so Σ decisions.saved_usd == the savings tally. A $0 plan swap's avoided $ is est-value, not a saving here.
        saved = (None if actual > 0 and base is None else
                 (base - actual) if actual > 0 and base > actual else 0.0)
        _basis = "best-value" if r.get("best_value") else "advisor"
        chosen = f"{r.get('provider')}:{r.get('model')}" if r.get("provider") else r.get("model")
        guard.record_decision(intent=(_call_corpus_accessors.resolve_calls_current() or {}).get("intent"),
                              requested_model=requested, requested_effort=r.get("requested_effort"),
                              chosen_model=chosen, chosen_effort=r.get("chosen_effort"),
                              counterfactual_usd=base, actual_usd=actual, saved_usd=saved, basis=_basis,
                              why=r.get("substitution"), reason_class=r.get("decision_reason_class"),
                              call_id=r.get("call_id"))
        if saved is not None and saved > 0:               # metered → cheaper metered: a real counterfactual saving
            guard.record_saving(_basis, saved)
    except Exception:
        pass


# THE IN-PROCESS WARN-ONCE LEDGER for silent model swaps — the deliberate twin of pricing.UNPRICED_SEEN (a
# per-process notice registry, not a cache). MONOTONIC BY DESIGN: a (requested → served) pair, once announced,
# stays announced for the life of the process, so a bulk loop that swaps the same pair 1,000× prints ONE line,
# not a thousand. There is no staleness to handle — an entry never goes out of date (the pair either has been
# announced this process or has not) and is never cleared; it is bounded by the tiny number of DISTINCT swap
# pairs seen (a handful of models). `_warn_once_if_substituted` is its only writer.
_SUBST_WARN_LEDGER = set()
# Same once-only, process-lifetime contract + bound (a handful of distinct call-classes) as _SUBST_WARN_LEDGER:
# `_warn_once_caller_maxtokens` is its only writer. Staleness is harmless (worst case a duplicate advisory line).
_MAXTOK_WARN_LEDGER = set()


def _warn_once_caller_maxtokens(key, passed):
    """Announce — LOUD, once per call-class — that a caller passed an explicit max_tokens that spendguard IGNORED.
    spendguard OWNS the output budget (output_budget): max_tokens is a CEILING billed on ACTUAL tokens, so the budget is
    the model's real ceiling (or the 32K floor) — a caller value can only ever set it too LOW and truncate a real answer.
    The fix is to STOP passing it. Returns the message on the first announcement (for tests), else None.

    Dedup is the module-level _MAXTOK_WARN_LEDGER memo (process-lifetime, bounded to distinct call-classes): its staleness
    is harmless by construction — the worst case of a lost entry is one repeated advisory line, never a wrong result."""
    if key in _MAXTOK_WARN_LEDGER:
        return None
    _MAXTOK_WARN_LEDGER.add(key)
    msg = ("[spendguard] caller output-cap arguments are deprecated: max_tokens=%s passed (%s) — IGNORED. "
           "spendguard owns the output cap NAME and VALUE; autotune/output_budget sets both. "
           "Callers MUST NOT pass max_tokens, max_completion_tokens, or max_output_tokens."
           % (passed, key))
    config.warn_once(
        "[spendguard] caller output-cap arguments are deprecated and ignored. Spendguard owns the output cap "
        "NAME and VALUE through autotune/output_budget and the model catalog. Callers MUST NOT pass "
        "max_tokens, max_completion_tokens, or max_output_tokens.")
    return msg


def _warn_once_if_substituted(r):
    """Announce — LOUD, and exactly ONCE per (requested → served) pair — that an EXPLICITLY-NAMED model was
    silently swapped by a lane/bandit substitution. A best-value delegation is intentional and prints its own
    notice, so it is exempted below.

    A caller who NAMED a model and gets a different one recorded (`substituted_from`) is fine for ordinary
    utilisation routing, but SILENTLY WRONG for a MEASUREMENT — a bakeoff, a cross-vendor panel, any call where
    WHICH MODEL ANSWERED is the result (the 2026-08-29 'consensus panel was one model' class). The swap was
    already recorded in `substituted_from`, but a measurement caller does not read that field; this makes it
    VISIBLE and names the fix.

    Returning None on a REPEAT of the same pair is the intended once-only contract (see the ledger note above),
    not a dropped warning. Returns the message on the FIRST announcement (for tests), else None. Pin the vendor
    with no_substitution=True."""
    if not isinstance(r, dict):
        return None
    sub_from, served = r.get("substituted_from"), r.get("model")
    if not sub_from or r.get("best_value") or sub_from == served:
        return None                                      # no swap · best-value (intentional, already noted) · self
    pair = (sub_from, served)
    if pair in _SUBST_WARN_LEDGER:                        # already announced this process → once-only, by contract
        return None
    _SUBST_WARN_LEDGER.add(pair)
    msg = (f"[spendguard] you named {sub_from!r} but it was served by {served!r} (lane/bandit substitution). If "
           f"the MODEL is the measurement (bakeoff / cross-vendor panel), pass no_substitution=True to pin it.")
    import sys as _syssub
    print(msg, file=_syssub.stderr)
    return msg


def _default_reasoning_is_best_value():
    """Is the config-scoped best-value DEFAULT armed? Env SPENDGUARD_DEFAULT_REASONING wins, else config
    advisor.default_reasoning. Default OFF (unset). Mirrors the env-then-config pattern used across the package."""
    import os
    v = os.getenv("SPENDGUARD_DEFAULT_REASONING")
    if v is not None:
        return v.strip().lower() == "best-value"
    from ... import config
    return str(config._cfg_get("advisor", "default_reasoning", "") or "").strip().lower() == "best-value"


def _route_through_queue_enabled():
    """Is 'route every labelled synchronous call through the durable lane_queue' armed? Env
    SPENDGUARD_ROUTE_THROUGH_QUEUE wins, else config advisor.route_through_queue. ON by default now that the queue
    write is POOLED (~46us/call, measured — was ~950us/op per-op) so recording every labelled call is cheap: a leased
    row gives observability + crash-recovery + priority/SLA metadata, and a non-deliberate record failure runs the
    call UNRECORDED (never gates the result). Opt OUT with advisor.route_through_queue=false or
    SPENDGUARD_ROUTE_THROUGH_QUEUE=0."""
    import os
    v = os.getenv("SPENDGUARD_ROUTE_THROUGH_QUEUE")
    if v is not None:
        return v.strip().lower() in ("1", "true", "yes", "on")
    from ... import config
    return bool(config._cfg_get("advisor", "route_through_queue", True))


def _manage_all_enabled():
    """Is UNIVERSAL ADMISSION armed — should a plain labelled adapters.call be PACED through the dispatch governor
    (concurrency + RPM + TPM), not just recorded? This is what makes 'with a managed queue, no user ever sees a 429'
    real: without it, only governed=True / bulk_delegate fans are paced, so a serial caller (or a consumer's own thread
    pool) blows a provider's tokens/minute ceiling. ON by default (the governor is cheap when uncontended, and TPM/RPM
    pace only once a real per-vendor limit is configured or learned). Env SPENDGUARD_DISPATCH_MANAGE_ALL wins, else
    config dispatch.manage_all. Kill switch SPENDGUARD_DISPATCH_OFF=1 disables ALL admission underneath this."""
    import os
    v = os.getenv("SPENDGUARD_DISPATCH_MANAGE_ALL")
    if v is not None:
        return v.strip().lower() in ("1", "true", "yes", "on")
    from ... import config
    return bool(config._cfg_get("dispatch", "manage_all", True))


def _apply_best_value_default(reasoning, intent, sig, no_substitution, probe):
    """Config-scoped default (opt-in; OFF unless advisor.default_reasoning='best-value'): turn reasoning=None into
    'best-value' for a LABELLED (intent/sig), UNPINNED, non-probe call — so delegated work routes to the cheapest
    (model, effort) whose MEASURED quality holds, without every caller opting in. Returns reasoning UNCHANGED in
    every other case: an explicit reasoning (the caller always wins), a pinned (no_substitution) call, a probe, an
    UNLABELLED call (no intent/sig — the default never triggers prompt-inference), or the default disabled. Pure +
    side-effect-free so the policy is unit-tested without a live call; best_value still degrades to the caller's own
    model when there is no measured evidence, so this can only ever pick a measured-equal-or-better arm."""
    if reasoning is not None or no_substitution or probe or not (intent or sig):
        return reasoning
    return "best-value" if _default_reasoning_is_best_value() else reasoning


def _model_selection_contract_error(model, reasoning, intent, sig, metered_only, no_substitution, measurement, probe):
    """Refuse only a measurement whose required named (model, effort) is absent; otherwise return None."""
    if model is None and measurement:
        return ("a measurement needs a named (model, effort); an unnamed model cannot be measured. Pass an explicit "
                "model, or drop measurement to let spendguard choose a default.")
    return None


class CallResult(dict):
    """The result of `adapters.call` — a dict (every existing `r["text"]` / `r.get(...)` keeps working unchanged) that
    ALSO exposes its keys as ATTRIBUTES, so `r.text` / `getattr(r, "text")` returns the text instead of silently None.

    The footgun this closes (measured by a caller): `getattr(r, "text", None) or r`. A PLAIN dict has no `.text`
    ATTRIBUTE (the text lives at `r["text"]`), so getattr returned None and `or r` yielded the WHOLE dict — which the
    batch then parsed as an empty answer ($0, 'concepts missing'), with nothing erroring. With this subclass `r.text`
    resolves to `r["text"]`, so the idiom works. Attribute access to a key returns its value (None when the key is
    present-but-None, e.g. text on an error result); an attribute that is NOT a key raises AttributeError — normal
    Python, never a silent None, so a typo fails loudly rather than reading as 'no value'."""
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def _returns_callresult(fn):
    """Wrap every `call` result in CallResult so no branch leaks a bare dict and its `.text` returns None.
    Non-dict results pass through. Nested vision calls retain the task read timeout; their provider attempts
    separately enforce the remaining whole-call deadline, including retries. Other nested calls receive the
    remaining deadline directly. The logical call also owns its successor disclosure, including early refusals.
    The same safety-without-opt-in rule applies to truncation in call()."""
    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        state = _applied_deadline_context.get()
        owner = state is None
        if owner:
            timeout = kwargs.get("timeout_s", args[6] if len(args) > 6 else None)
            seconds = float(timeout) if timeout is not None else None
            started_at = time.monotonic()
            stated = seconds is not None and not _execution_accessors.measured_deadline_context.get()
            state = {"seconds": seconds, "basis": "caller_timeout" if seconds is not None else
                     "provider_default_unknown", "attempts": [],
                     "started_at": started_at, "deadline_at": started_at + seconds if seconds is not None else None,
                     "lane_selected": False, "caller_stated": stated,
                     "requested_seconds": seconds if stated else None, "ceiling_s": None}
            token = _applied_deadline_context.set(state)
        elif state["deadline_at"] is not None and not (kwargs.get("_no_guard") and kwargs.get("images")):
            remaining = max(0.0, state["deadline_at"] - time.monotonic())
            if len(args) > 6:
                args = (*args[:6], remaining, *args[7:])
            else:
                kwargs["timeout_s"] = remaining
        try:
            if kwargs.get("_successor_notice"):
                state["substitution_notice"] = kwargs["_successor_notice"]
            r = fn(*args, **kwargs)
            if isinstance(r, dict):
                if state.get("substitution_notice"):
                    r.setdefault("substitution_notice", state["substitution_notice"])
                r = CallResult({**r, **_applied_deadline_fields(state)})
            return r
        except (_admission_refusal_errors.LaneRetryableRefusal,
                _admission_refusal_errors.LaneUnavailableRefusal) as refusal:
            for name, value in _applied_deadline_fields(state).items():
                setattr(refusal, name, value)
            if state.get("substitution_notice"):
                refusal.substitution_notice = state["substitution_notice"]
            raise
        finally:
            if owner:
                _applied_deadline_context.reset(token)
    return _wrapped


def _restore_adapter_call_thread(fn):
    """Keep a call's context and admissions scoped across every early exit and stop."""
    @functools.wraps(fn)
    def _restore_adapter_thread_result(*args, **kwargs):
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
    return _restore_adapter_thread_result


class _FallbackAdmissionHandoff:
    """Move a logical call between lane and metered slots, restoring a caller-owned slot."""

    def __init__(self, owned_admission):
        self.owned_admission = owned_admission
        self.primary_released = False
        self.reserved_caller = False
        self.caller_token = None

    def release_primary(self):
        if self.primary_released:
            return
        from spendguard.manage.token_operations import dispatch
        if self.owned_admission is not None:
            self.owned_admission.release()
        elif dispatch._held() and dispatch._held()[-1] is not None:
            self.caller_token = dispatch.reserve_caller_admission_for_fallback()
            self.reserved_caller = True
        self.primary_released = True

    @contextlib.contextmanager
    def metered_attempt(self, vendor, model, deadline_s, est_tokens):
        from spendguard.manage.token_operations import dispatch
        self.release_primary()
        admission = dispatch.admit(vendor, model, deadline_s, est_tokens=est_tokens, shed=False, skip_lane=True)
        try:
            if not admission.ok or not admission.held and not dispatch.dispatch_disabled():
                raise _admission_refusal_errors.LaneRetryableRefusal(
                    f"metered recovery admission refused: {admission.error or admission.refusal_kind}")
            yield
        finally:
            admission.release()

    def restore_caller(self):
        if self.reserved_caller:
            from spendguard.manage.token_operations import dispatch
            dispatch.restore_reserved_caller_admission(self.caller_token)
            self.reserved_caller = False


@contextlib.contextmanager
def _metered_fallback_admission(handoff, vendor, model, deadline_s, est_tokens):
    """Give raw calls a temporary handoff; the public call restores its own handoff."""
    active_handoff = handoff or _FallbackAdmissionHandoff(None)
    try:
        with active_handoff.metered_attempt(vendor, model, deadline_s, est_tokens):
            yield
    finally:
        if handoff is None:
            active_handoff.restore_caller()


def _begin_adapter_call_linkage(corpus, aliases, internal_call, probe):
    """Give an independent nested call a row id while retaining its parent link."""
    before = dict(corpus.resolve_calls_current() or {})
    inherit_root = aliases.pop("_inherit_root_call", False)
    inherited = internal_call or inherit_root
    parent = before.get("root_call") if not inherited else None
    root = before.get("root_call") if inherited else None
    if not root and not internal_call and not probe:
        from ... import config as retention_config
        root = retention_config.uid()
        corpus.resolve_calls_set_context(root_call=root, attempt=1)
        if parent:
            corpus.resolve_calls_set_context(parent_call=parent)
    return before, root


def _finish_adapter_call_handoff(handoff, owned_here, corpus, before, admission):
    """Restore the reserved caller slot and call context at every exit."""
    try:
        if owned_here:
            handoff.restore_caller()
    finally:
        corpus._local.ctx = before
        if admission is not None:
            admission.release()


def exact_route_executor_spec(lane, provider):
    """Return whether the configured executor matches and its import target."""
    lane_spec = _LANES.get(provider, (None, None))
    enabled = lane_spec[0] == lane and _executor() in ("pool", lane)
    return enabled, lane_spec[1], __package__


def exact_route_lane_is_cooling(lane):
    """Read the current lane cooldown through its execution owner."""
    return _lane_cooling(lane)


def exact_route_model_is_cooling(lane, model):
    """Read the current model cooldown through its execution owner."""
    return _lane_model_cooling(lane, model)


def _exact_lane_state_gates(*, enabled=None, marked_unserved=None, model_cooling=None, lane_cooling=None,
                            health=None, auth=None, headroom=None):
    """Evaluate dispatch's state predicates from a supplied snapshot, without I/O."""
    gates = (("executor-disabled", enabled, True),
             ("marked-unserved", marked_unserved, False),
             ("cooling", model_cooling, False),
             ("lane-cooling", lane_cooling, False),
             ("health", health, True),
             ("auth", auth, True),
             ("headroom", headroom, True))
    return {name: {"status": ("unknown" if value is None else
                              "pass" if value == passing else "fail"),
                   "evidence": value}
            for name, value, passing in gates}


def _exact_lane_gate_reason(*, enabled, marked_unserved, model_cooling):
    """Return the first exact-model exclusion from the dispatch gate chain."""
    gates = _exact_lane_state_gates(enabled=enabled, marked_unserved=marked_unserved,
                                    model_cooling=model_cooling)
    return next((name for name, result in gates.items() if result["status"] == "fail"), None)


def _resolve_lane_drop_preflight(model, no_substitution, measurement, metered_only, allow_metered_fallback,
                                 resolved_from, resolution, intent=None):
    # LANE-DROP PREFLIGHT (lane_servability) — a model a $0 LANE is MEASURED to no longer serve (a plan dropped it:
    # codex-cli 0.160.1 dropped gpt-5.6-sol on 2026-10-06 while the metered API kept it) must not be dispatched to
    # that lane: the lane rejects it and the work churns to the paid API, call after call — a temporary (lane,model)
    # cooldown only RATE-LIMITS the re-failures (measured: it bled all day on a ~900s re-fail cycle), it cannot stop a
    # PERMANENT drop. For a pinned call (no_substitution/measurement) keep the LITERAL model but force the METERED API,
    # which still serves it, so a measurement is never silently swapped; otherwise resolve to the lane's served model
    # so the work stays $0. Recorded via resolved_from/resolution exactly like served_substitute — never silent.
    try:
        _ldprov = provider_for(model)
    except ValueError:
        return model, metered_only, resolved_from, resolution
    try:
        _ldraw = model.split(":", 1)[1] if ":" in model else model
        _ldlane = _LANES.get(_ldprov, (None, None))[0]
        if _ldlane:
            from ... import lane_servability as _ld_ls
            _ld_ls.expire_lane_unserved_marks(_ldlane)
        _ldenabled = bool(_ldlane and _executor() in ("pool", _ldlane))
        _ldmarked = bool(_ldenabled and _ldraw in set(
            _reference_data_accessors.resolve_lane_unserved_ids(_ldlane) or []))
        if _exact_lane_gate_reason(enabled=_ldenabled, marked_unserved=_ldmarked, model_cooling=False) == "marked-unserved":
            if no_substitution or measurement:
                _raise_no_metered_fallback_refusal(_ldlane, "model marked unserved", model, allow_metered_fallback or metered_only,
                                                   **({"intent": intent} if intent else {}))
                metered_only = True
            else:
                from ... import lane_servability as _ld_ls
                _ldsub, _ldwhy = _ld_ls.lane_served_substitute(_ldlane, _ldraw)
                if _ldsub and _ldsub != _ldraw:
                    if resolved_from is None:
                        resolved_from, resolution = f"{_ldprov}:{_ldraw}", _ldwhy
                    model = f"{_ldprov}:{_ldsub}"
                else:
                    _raise_no_metered_fallback_refusal(_ldlane, "model marked unserved and no substitute", model, allow_metered_fallback or metered_only,
                                                       **({"intent": intent} if intent else {}))
                    metered_only = True
    except _admission_refusal_errors.SpendGateRefused:
        raise
    except Exception:
        raise                                           # an unreadable servability state cannot authorize billing
    return model, metered_only, resolved_from, resolution


def _raised_call_result():
    """Describe the error now leaving a direct call, so its durable record names the error class."""
    error = sys.exc_info()[1]
    if error is None:
        return {"error": "call produced no result"}
    return {"text": None, "error": str(error), "error_type": type(error).__name__}


def _adapter_error_allows_base_fallback(result):
    """Only transport/provider failures may trigger another paid model call."""
    return (isinstance(result, dict) and result.get("error") and not result.get("truncated")
            and not result.get("schema_violation") and not result.get("_usage_recorded")
            and result.get("status_code") not in (429, 529))


@_returns_callresult
@_restore_adapter_call_thread
def call(model, prompt, max_tokens=None, system=None, reasoning=None, schema=None, timeout_s=None,
         sig=None, intent=None, retries=2, files=None, _no_guard=False, no_metered_fallback=False, images=None,
         no_substitution=False, measurement=False, metered_only=False, executor=None, base_fallback=None, _probe=False, _route=True,
         _internal_pin=False, _coalesce_eligible=True, temperature=None, top_p=None, seed=None,
         soft_deadline_s=None, auth_over_quota=False, decomposition=None, allow_metered_fallback=False, **aliases):
    """Run one one-shot prompt through the governed model/lane router.

    For a classification, gate, or doctrine verdict, pass a stable caller ``intent`` and explicit
    ``reasoning="best-value"``: measured quality evidence chooses the cheapest qualifying (model, effort), the matching
    configured subscription lane is tried first. Metered fallback requires ``allow_metered_fallback=True``. The caller
    names the job intent rather than inventing a model id; configured lane ids come from ``advisor.lane_models`` and
    are exposed by ``spendguard lanes --catalog``. Codex/Kimi use default-on warm daemons (Codex measured ~5s
    warm; >75s is cold ``codex exec`` only). See README.md's routing cheat-sheet.

    A CallResult IS a dict — every `r["text"]` / `r.get(...)` works unchanged — that ALSO exposes its keys as
    ATTRIBUTES, so `r.text` / `getattr(r, "text")` returns the text. The bare-dict version had no `.text` attribute,
    so `getattr(r, "text", None) or r` silently yielded the whole dict (a caller then parsed it as an empty answer).

    `governed=True` (a kwarg carried via **aliases) runs THIS call inside the dispatch GOVERNOR — for a caller
    fanning many concurrent calls (a bakeoff / review panel). It bounds per-lane/vendor in-flight, and on a
    saturated $0 lane SHEDS to that lane's metered twin instead of a per-call metered spill (the shared
    dispatch.admit brain, identical to vendor_call.call); a saturated metered vendor (or no_metered_fallback)
    returns a TYPED deadline dict. `timeout_s` is the queue-wait bound (derived from measured latency if omitted).
    Same dict return, same no_substitution/intent/metered_only semantics. A SINGLE call omits governed (no overhead).

    `metered_only=True` FORCES the paid metered API and SKIPS the subscription lane entirely (the opt-in metered
    HALF of the atomic lane→metered pair). Use it for a consistency-sensitive fan (a verdict-cached refuter) that
    needs the concurrency-invariant metered path serial-equivalently — where riding the $0 lane CLI (its own
    reasoning scale + warm-daemon concurrency) would drift the verdict. Default False = the lane serves first and a
    miss falls back to the metered API (the cheap, faithful-for-capability default). A vision call (`images=`) is
    metered by construction regardless.

    `executor=` is a thread-safe per-call override of the ambient executor selection; None leaves current
    environment/config behavior unchanged.

    `measurement=True` declares that WHICH MODEL answers IS the result — a bakeoff, a cross-vendor panel, a priced
    A/B — and so IMPLIES no_substitution: the named model answers or the call errors, never a silent lane/bandit swap
    to a different (often ~100x) model that would attribute the number to the wrong model. It is an EXPLICIT flag, not
    inferred from the intent text (keyword-guessing would mis-pin an intent like 'measurement-conversion' and wrongly
    block a permitted fallback). Unlike metered_only it does NOT force the metered API (a $0 lane that CAN serve the
    named model is fine); it only forbids changing the model.

    `files=[path, …]` is the INPUT twin of the output guard below: each path is assembled into the prompt as a
    WHOLE, stamped, self-verified block by llm_files.attach_many (raises rather than send a partial file). The
    caller hands PATHS, so it has no way to pre-truncate a file into the prompt — the same discipline the output
    side applies to never reading a truncated reply as a short answer.

    THE TOKEN CONTROLS LIVE HERE, IN THE ONE FUNCTION EVERY CALL ALREADY GOES THROUGH. They were built
    twice over and wired nowhere: bulkgate.resolve_is_truncated ("a fact, not a guess") had no caller outside its
    module, bulkgate.resolve_maxtokens learned the p99 output length per call-class and no judging script used it,
    and vendor_call.input_limit had exactly one caller — a probe script. So every caller hand-picked a
    number and then read the reply as if the number had been right.

    The first attempt at fixing this put the logic in a SIBLING function (call_complete) and left this one
    free to return a cut body. That is opt-in safety, which is the same failure one level up: an hour after
    it shipped, 1 of 9 judging scripts used it, and a name-review re-run came back with 40 of 79 groups
    "UNREVIEWED" that were really just truncated. A control the caller must remember to use is a control
    that will not be there when it matters, so both now happen unconditionally, here.

    INPUT AND OUTPUT ARE INDEPENDENT — bounded by DIFFERENT model numbers, neither constraining the other:
      INPUT   the prompt is measured against the model's INPUT window (pricing.max_input_tokens) BEFORE sending.
              Over it → an explicit error, not a request the vendor silently clips. This never touches max_tokens.
      OUTPUT  the reply budget floors at TOKEN_FLOOR and is clamped by the model's OUTPUT ceiling
              (pricing.max_output) — set from the OUTPUT axis alone, never lowered by how large the input was.
              A reply the provider marks as cut off is RETRIED at double the budget; if it still will not fit,
              text=None and truncated=True, so a truncated body can never be read as a short answer.

    Spendguard OWNS the output-cap parameter NAME and VALUE: autotune/output_budget selects the value and
    the model catalog selects its wire name. Callers MUST NOT pass `max_tokens`, `max_completion_tokens`,
    or `max_output_tokens`; these compatibility arguments are deprecated and ignored with a one-time warning.

    `sig` names the call-class for measured output telemetry. `intent` is the caller-facing ALIAS for it (the job-type label
    advise/best-value/attribution key on): pass either — most callers pass one; if both, `sig` is the finer
    call-class and `intent` the job-type. `reasoning` (minimal|low|medium|high) sets reasoning effort for
    gpt-5/o-series models; defaults to 'minimal' for them (default-medium reasoning eats the token budget →
    empty output, and costs more — wrong for simple classify/extract calls).
    `reasoning="best-value"` DELEGATES the choice: spendguard resolves the cheapest (model, effort) whose MEASURED
    good_rate for this intent clears the bar (from advise.ranked — $0, no LLM), swaps `model` to it, and PINS it so
    the bandit cannot re-swap. With no measured evidence for the intent it keeps the named model (honest); with
    no_substitution it titrates EFFORT for the named model only. The chosen arm is stamped substituted_from/best_value
    so the saving+decision are booked against the counterfactual (what the named model would have cost).

    `temperature`/`top_p`/`seed` are DETERMINISM knobs honored ONLY on a measurement call (measurement=True) — refused
    on a production call, where a silently-varying governed result is a wrong-result risk. They exist because without
    determinism a priced A/B needs n replicates to separate the effect from run noise (MEASURED: the same arm on the
    same 300 concepts with byte-identical prompts swung 7.7%↔31.8% — a 24-pt nondeterminism band against a 5.6-pt
    between-arm signal, ~4x the effect, so two single-run comparisons ordered the arms oppositely and both looked
    clean). A $0 subscription LANE CLI has no temperature/seed channel, so setting any of these FORCES the metered API
    for that call (and pins the model) — honoring the knobs rather than silently ignoring them on a lane, which would
    reproduce the very artefact. seed is OpenAI-only (anthropic has no seed); it is dropped with a notice on anthropic.
    The knobs sent are stamped on the result as `gen_params` so a replicate is distinguishable from an effort change.

    PARAMS a consumer commonly passes (all optional): `timeout_s` bounds the request — a client-side cancel that
    actually STOPS the call (and its billing), not merely the wait; it applies to BOTH the lane and the API path.
    `schema` (a JSON Schema) forces STRUCTURED output — a forced tool-call on anthropic, response_format
    json_schema/json_object elsewhere. `no_metered_fallback=True` makes a lane MISS return an error instead of
    paying the API ($0 by construction). `no_substitution=True` PINS THE VENDOR: it suppresses BOTH lane-bandit
    load-balancing (proactive) and lane-failover substitution (reactive), so the requested model answers or errors —
    never a silent swap. Use it whenever the VENDOR IS THE MEASUREMENT (a cross-vendor consensus panel, a 2-judge
    adjudication): the bandit in optout mode can otherwise run one model in place of four while every result keeps
    its requested label. `images=[path | data: URL, …]` sends a VISION request — each image is
    loaded once, priced by the PIXEL rule (content_tokens, not the text tokenizer), and the call rides the
    metered API (the subscription lanes are text-only CLIs, so a vision call skips them: executor='api').

    `soft_deadline_s` requests cancel-on-proven-zero-billable behavior. Current adapter transports are blocking
    (non-streaming SDK calls and CLI wrappers) and expose neither a first-billable-token event nor a live cancel
    handle, so they fail safe: run to completion and report `stall_outcome='produced_tokens_ran'`. Transport authors
    can use escalation_ladder.cancel_on_zero_billable when they add those two capabilities.

    RETURNS a dict — NEVER raises — with the SAME keys on success and failure, so a caller never has to guess:
      text          the answer (str), or None on any failure / a reply truncated past its retry
      cost          $ for THIS call: 0.0 = served by a $0 subscription LANE, a positive number = metered API,
                    None = refused/errored (nothing spent)
      executor      WHICH path served or attempted it — a lane name ('claude-code' | 'codex' | 'gemini' |
                    'zai-coding') or 'api' (the metered provider). This is how a caller tells LANE-vs-API from
                    the result alone, on success AND on error.
      in_tok/out_tok/latency/finish_reason  usage + why the reply ended (finish_reason 'length' = truncated)
      substituted_from  present when a lane miss was served by a DIFFERENT lane/model (provenance)
      applied_deadline_s, deadline_basis, deadline_attempts  applied whole-call deadline, its selection basis,
                    and per-attempt lane/provider, timeout_s and elapsed_s; an unknown provider default is None.
      requested_deadline_s  the caller's own timeout_s (None when none was given). When the applied deadline is
                    LOWER than requested because the declared per-route ceiling reduced it, deadline_basis is
                    'lane_ceiling_clamped' and deadline_ceiling_s names the ceiling that was applied
                    (advisor.lane_deadline_ceilings_s[lane], else advisor.bulk_deadline_ceiling_s).
      on FAILURE (error is non-None): error (one-line message), error_type (the exception CLASS — e.g.
                    APITimeoutError [deadline] vs APIConnectionError [transport] vs NotFoundError [bad model]),
                    status_code (HTTP status if any), provider_error (the real response BODY, not the one-line
                    str), cause (the underlying error behind a generic wrapper — 'Connection error.' ←
                    'ConnectTimeout'), retry_after (seconds, if the provider sent one)."""
    _caller_deadline_at = time.monotonic() + float(timeout_s) if timeout_s is not None else None
    try:
        _start_consumer_registration()
    except Exception:
        pass
    _model_defaulted = not model
    _model_default_reason = None
    _successor_notice = aliases.pop("_successor_notice", None)
    _successor_defer = aliases.pop("_successor_defer", False)
    # metered_only pins ordinary routing to the named provider and model. Recovery from an unavailable model still
    # follows the successor contract unless the caller explicitly forbids substitution or requests measurement.
    # ENSURE-SUCCESS INPUT NORMALISATION — accept the kwargs a caller NATURALLY reaches for and translate them to the
    # canonical parameter, instead of a cryptic TypeError (the "users try to use it and fail" class, caught by a live
    # run: a caller wrote reasoning="best-value", intent=… and got `unexpected keyword argument 'intent'`). Aliases are
    # unambiguous RENAMES; the canonical param wins if BOTH are given; a genuinely unknown kwarg fails LOUDLY with
    # guidance — never silently swallowed, because a dropped generation param is a silent wrong-result.
    if aliases:
        _ALIASES = {"effort": "reasoning", "reasoning_effort": "reasoning"}
        # Deprecated output caps remain accepted for compatibility, never advertised as generation controls.
        for _cap_alias in ("max_output_tokens", "max_completion_tokens"):
            if _cap_alias in aliases:
                _ignored_cap = aliases.pop(_cap_alias)
                if max_tokens is None:
                    max_tokens = _ignored_cap
        # Two kinds of kwarg are NOT public renames and must be skipped here, or they die with a spurious
        # 'unexpected keyword' TypeError BEFORE the pop that owns them runs (this reject loop precedes the pops):
        #   • `governed` — a documented feature kwarg carried via **aliases, popped at the dispatch-governor step below;
        #     without the skip every governed=True concurrent-fan / governed=False single call dies here.
        #   • ANY `_`-prefixed kwarg — spendguard-INTERNAL by convention (`_conn_tries`/`_t_conn0`, …), forwarded by the
        #     429/529 connection-retransmit RECURSION (bottom of this function) and popped at L~1053. Skipping the whole
        #     underscore CLASS (not an enumerated pair) future-proofs it: a new internal kwarg a recursion forwards can
        #     never reintroduce the crash where every retried call died with `unexpected keyword '_conn_tries'`.
        # Public (non-underscore) kwargs are still validated — a genuinely unknown one fails LOUDLY below.
        _FEATURE_KW = {"governed"}
        _canon = {}
        for _k in list(aliases):
            if _k.startswith("_") or _k in _FEATURE_KW:   # internal (underscore-prefixed) + documented feature kwargs: pops own them
                continue
            _c = _ALIASES.get(_k)
            if not _c:
                raise TypeError(
                    "call() got an unexpected keyword %r. Pass: model, prompt, "
                    "reasoning=minimal|low|medium|high|best-value (alias "
                    "effort/reasoning_effort), intent (alias sig), system, schema, timeout_s, files, images, "
                    "no_metered_fallback, no_substitution, retries. Generation knobs temperature/top_p/seed are "
                    "accepted ONLY on a measurement call (measurement=True) — a deterministic A/B path; other knobs "
                    "(stop, frequency_penalty, …) are not surfaced by the governance layer." % _k)
            _canon[_c] = aliases[_k]
        if "reasoning" in _canon and reasoning is None:
            reasoning = _canon["reasoning"]

    # Warn at the public boundary, before a subscription lane or any preflight can return early.
    # Internal retries already carry the governed budget; they are not caller-supplied caps.
    if (max_tokens is not None and not _no_guard and not _probe
            and not getattr(_resolve_guard, "on", False) and not getattr(_heal_guard, "on", False)):
        _warn_once_caller_maxtokens(sig or intent or model, max_tokens)
        max_tokens = None

    # `intent` is the caller-facing ALIAS for `sig` (the job-type label advise/best-value/attribution key on). A
    # caller who reaches for intent= — the natural thing to pass for reasoning="best-value" — gets it honoured, not a
    # TypeError, and the same tag fixes the "PAID call with NO intent → (none)" attribution gap. When both are given,
    # sig names the finer call-class (its measured p99 sizes the output budget) and intent the job-type (best-value
    # below prefers it explicitly); when only intent is given it becomes the sig too, so one tag drives everything.
    if intent is not None and not sig:
        sig = intent

    # METERED_ONLY ⟹ NO_SUBSTITUTION. A metered_only caller is a JUDGE whose verdict must be REPRODUCIBLE on the model
    # it named — a cross-vendor panel where the MODEL is the measurement. Skipping the $0 lane (metered_only's own job,
    # applied at dispatch) is NOT enough on its own: the best-value / utilisation bandit picks the model EARLIER than
    # lane routing, so an un-pinned metered_only call gets its model swapped anyway (measured: a warden cross-check named
    # gpt-5-nano and was served claude-opus-4-8 via the claude-code lane), collapsing the cross-vendor panel to one
    # vendor — and the swapped model's reply then failed to scatter, so every verdict came back empty. Pinning the vendor
    # for a reproducibility-critical caller cannot harm it and closes the 2026-08-29 "cross-vendor panel was one model"
    # gap at its structural root, not per-intent in a denylist. An unavailable model may still move to its successor;
    # only an explicit no_substitution or measurement request forbids that recovery.
    if metered_only:
        no_substitution = True

    # MEASUREMENT ⟹ NO_SUBSTITUTION. A measurement call — one where WHICH MODEL answered IS the result (a bakeoff, a
    # cross-vendor panel, a priced A/B) — must be served by the model the caller NAMED, or the number is attributed to
    # the WRONG model (measured by a caller: a bakeoff naming gpt-5-nano was served claude-opus-4-8 via a lane, ~100x
    # the price, silently collapsing the comparison). The caller declares this EXPLICITLY with measurement=True, which
    # pins the vendor exactly like metered_only, BEFORE the best-value default and the utilisation bandit run below.
    # It is a FLAG, never an inference from the intent string: "does this intent denote a measurement?" is a meaning
    # judgement that keyword-matching gets wrong (e.g. 'measurement-conversion' is not a model-measurement, and forcing
    # no_substitution there would wrongly block a permitted fallback), so the caller states it rather than spendguard
    # guessing. The bakeoff / titration / recommend paths that ARE measurements already pass no_substitution=True.
    if measurement:
        no_substitution = True

    _model_contract_error = _model_selection_contract_error(
        model, reasoning, intent, sig, metered_only, no_substitution, measurement, _probe)
    if _model_contract_error:
        from spendguard.manage.admission.spend_refusal_error import ModelSelectionContractRefused
        raise ModelSelectionContractRefused(_model_contract_error)

    # Unnamed measurement → refused above; labelled best-value → router picks; every other unnamed call → the
    # declared default model (advisor.default_model).
    _effective_reasoning = _apply_best_value_default(reasoning, intent, sig, no_substitution, _probe)
    _best_value_selects = (isinstance(_effective_reasoning, str)
                           and _effective_reasoning.strip().lower() == "best-value" and bool(intent or sig))
    if model is None and not _best_value_selects:
        # No metered_only forward: _chat_default_model_resolution only ever returns a priced (metered-capable)
        # model, so a metered_only=True caller is satisfied by construction — threading the flag would imply a
        # filter that does not exist, and would read as a paid-routing edge it is not.
        model, _model_default_reason = _chat_default_model_resolution()

    refuse_non_chat_catalog_kind(model)

    # DETERMINISM KNOBS (temperature/top_p/seed) — resolved from THREE precedence levels so the same capability is
    # usable per-call AND broadly: an explicit per-call arg WINS over a SCOPED default (`with adapters.generation(...)`
    # — a whole bakeoff / chat session) which wins over the CONFIG global (`generation` section). A $0 LANE CLI has no
    # temperature/seed channel, so ANY effective knob FORCES the metered API (and pins the model) — never silently
    # ignored on a lane (which reproduces the nondeterminism this path removes). The refusal is the STRAY-KWARG guard,
    # NOT a blanket ban: a bare per-call knob on a PRODUCTION call (no measurement, no operator-set default) is refused
    # because a silently-varying governed result is a wrong-result risk; a knob coming from measurement=True OR a
    # deliberate scoped/config default is an EXPLICIT, auditable opt-in and is allowed. Runs ONCE at the top (skipped on
    # the _no_guard re-entry _call_guarded makes); the RESOLVED values then ride **kw down to _call_once on both entries.
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    _ctx_now = _call_corpus_accessors.resolve_calls_current() or {}
    _ctx_gen = {k: v for k, v in (_ctx_now.get("gen_params") or {}).items() if v is not None}
    _cfg_gen = _generation_config_defaults()
    _explicit_gen = {k: v for k, v in (("temperature", temperature), ("top_p", top_p), ("seed", seed)) if v is not None}
    _gen_knobs = {**_cfg_gen, **_ctx_gen, **_explicit_gen}      # config < scoped context < explicit per-call
    _gen_knobs = {k: v for k, v in _gen_knobs.items() if v is not None}
    if _gen_knobs and not _no_guard:
        _declared = bool(measurement or _ctx_now.get("measurement") or _ctx_gen or _cfg_gen)
        if _explicit_gen and not _declared:
            raise TypeError(
                "temperature/top_p/seed are refused on a production call (a silently-varying governed result is a "
                "wrong-result risk). They are honored for a measurement run (measurement=True) or inside a deliberate "
                "`with adapters.generation(...)` scope / `generation` config default — declare it: "
                "adapters.call(model, prompt, intent=..., measurement=True, temperature=0, seed=20261008). For a "
                "production call, control variance by replication, not by setting these.")
        # Thread the RESOLVED values down so a scoped/config default reaches _call_once even with no explicit arg.
        temperature, top_p, seed = _gen_knobs.get("temperature"), _gen_knobs.get("top_p"), _gen_knobs.get("seed")
        if not metered_only:
            _gen_lane = _LANES.get(provider_for(model), (None, None))[0]
            _raise_no_metered_fallback_refusal(_gen_lane, "generation knobs require metered dispatch",
                                               model, allow_metered_fallback, intent=intent or sig)
            metered_only = True
            no_substitution = True
            config.warn_once(
                "[spendguard] generation determinism (temperature/top_p/seed) is only honorable on the metered API — a "
                "$0 lane CLI has no such channel. Forcing the metered path so the knobs take effect (cost: metered, not "
                "$0). Source: " + ("per-call" if _explicit_gen else "scoped context" if _ctx_gen else "config global") + ".")

    # Preserve the CALLER'S contract before best-value or another internal routing choice pins its selected arm.
    # Plan admission may redirect an internally pinned discretionary choice, but never a caller's explicit pin.
    _caller_model_pin = bool(no_substitution or metered_only or measurement)
    # Owner 2026-12-20: a caller pin cannot override an explicitly protected lane.
    if _caller_model_pin and not _internal_pin and not metered_only:
        _pinned_lane = _LANES.get(provider_for(model), (None,))[0]
        _pinned_executor = executor.strip().lower() if executor is not None else _executor()
        if _pinned_lane and _pinned_executor in ("pool", _pinned_lane) and _pinned_lane in config.shed_lanes():
            from spendguard.manage.admission import LaneUnavailableRefusal
            raise LaneUnavailableRefusal(
                f"{_pinned_lane} is protected by advisor.shed_lanes; remove its protection before pinning this lane")

    # BASE-FALLBACK DEFAULT (tier-3 reliability). Auto-ON so a call yields SOME answer when a model's lane AND its
    # metered API both fail — EXCEPT where the model IS the measurement (no_substitution / metered_only pins it) or a
    # tiny probe, and except when the operator turns it off (advisor.base_fallback_default=false). An explicit
    # base_fallback= from the caller always wins (None = "decide here"). Same-provider by construction
    # (provider_base_model), so a pinned panel/judge is never silently moved to a different vendor. Read the caller's
    # ORIGINAL pinning here (before a lane-shed may set metered_only), so a shed call still gets the safety net.
    if base_fallback is None:
        try:
            _bf_default = str(config._cfg_get("advisor", "base_fallback_default", True)).strip().lower() \
                not in ("0", "false", "no", "off")
        except Exception:
            _bf_default = True
        base_fallback = _bf_default and not (no_substitution or metered_only or _probe)

    # INPUT-COMPLETENESS: fold whole, stamped, self-verified files into the prompt BEFORE the guards, so the
    # full payload is what _input_fits measures and a size overflow is refused here rather than clipped by the
    # vendor. Consumed here (not forwarded), so the _call_guarded → call(_no_guard=True) recursion below never
    # re-assembles. attach_many fails closed (PartialFileError) — a partial file never reaches a provider.
    if files:
        from ... import llm_files
        _block, _ = llm_files.attach_many(files)
        prompt = _block + "\n" + prompt
    if images:
        # load each image ONCE (path/data-URL → {data_uri, media_type, b64, w, h}); the loaded dicts thread through
        # so the input estimate and the request build never re-read the file. A vision call rides the metered API,
        # not a subscription lane (the lane CLIs are text-only) — _call_once forces that.
        images = [_load_image(i) for i in images]
    # AGENTIC MODEL RESOLUTION (transparent, cached) — do it HERE so the budget, guards, and dispatch all use the
    # SERVED id. If the vendor does not serve the requested id, an LLM picks the served model that best delivers what
    # was asked (a phantom or renamed id: gpt-5.6 → the served gpt-5.6-sol; gemini-3-flash → gemini-3-flash-preview).
    # It only ever CHANGES an id the vendor would otherwise reject, so a served id is untouched ($0 cache read); the
    # swap is RECORDED on the result (resolved_from/resolution) — never silent, never cross-VENDOR. Skipped inside the
    # resolver's own advisor call (_resolve_guard) so it cannot recurse. A DELIBERATE stop from the tiny resolver call
    # propagates (never a silent guess); any other resolver failure leaves the id as-is (the honest unserved path).
    _resolved_from = _resolution = None
    if model and not _no_guard and not _probe and not getattr(_resolve_guard, "on", False):
        from . import vendor_call as _successor_vendor
        try:
            _successor_provider = provider_for(model)
        except ValueError:
            _successor_provider = None  # Preserve the unresolved path for an unregistered model.
        if _successor_provider:
            _successor_raw = model.split(":", 1)[-1]
            _successor_lane = _LANES.get(_successor_provider, (None,))[0]
            _successor_executor = executor.strip().lower() if executor is not None else _executor()
            if metered_only or images or _successor_executor not in ("pool", _successor_lane):
                _successor_lane = None
            model, reasoning = metered_served_request(model, _successor_provider, _successor_lane, reasoning)
            _successor_raw = model.split(":", 1)[-1]
            _successor_decision = {"substitution_notice": _successor_notice} if _successor_notice else {}
            _successor_id = _successor_vendor.resolve_request_successor(
                _successor_provider, _successor_raw, _successor_decision, lane=_successor_lane,
                reasoning=reasoning, kind="chat")
            _successor_notice = _successor_decision.get("substitution_notice")
            if _successor_notice:
                _applied_deadline_context.get()["substitution_notice"] = _successor_notice
            if _successor_decision.get("error"):
                return {"vendor": _successor_provider, "model": _successor_raw, "text": None,
                        **_successor_decision}
            if _successor_notice:
                _resolved_from = model
                _resolution = _successor_notice["basis"].removeprefix("substitute decision: ")
                model = f"{_successor_provider}:{_successor_id}"
    if _successor_notice:
        # Keep the selected successor stable while retaining the caller's original admission policy.
        no_substitution = True
        _internal_pin = True
    # BEST-VALUE RESOLUTION — reasoning="best-value" delegates the (model, effort) choice to the MEASURED frontier:
    # the cheapest (model, effort) whose recorded good_rate for this intent clears the bar (best_value.resolve). It is
    # $0 and makes NO LLM call — the quality was already judged+recorded, so picking the cheapest arm that holds is
    # arithmetic on that evidence, not a fresh meaning call. Skipped for a probe or inside the resolver's own call.
    # Degrades HONESTLY: no measured evidence → keep the caller's model. The sentinel is CONSUMED here either way — it
    # must never reach the wire as a literal reasoning_effort (that would 400). A resolved choice is PINNED
    # (no_substitution) so the utilisation bandit cannot re-swap the model best-value deliberately chose.
    # CONFIG-SCOPED BEST-VALUE DEFAULT (opt-in; OFF unless advisor.default_reasoning='best-value'). A labelled,
    # unpinned, non-probe call that set no reasoning is defaulted to best-value here — so DELEGATED work auto-routes
    # to the measured cost×quality frontier without every caller opting in. No-op in every other case; the sentinel
    # it may set is consumed just below exactly like an explicit reasoning="best-value".
    # Capture whether best-value was EXPLICIT (the caller passed reasoning="best-value", delegating the model choice)
    # vs about to be INHERITED from advisor.default_reasoning — read BEFORE the default is applied, while `reasoning`
    # still says which. Drives the floor-preserving pin below.
    _bv_explicit = isinstance(reasoning, str) and reasoning.strip().lower() == "best-value"
    reasoning = _apply_best_value_default(reasoning, intent, sig, no_substitution, _probe)
    _bv_from = _bv_why = _bv_effort = None
    _pick = None
    if isinstance(reasoning, str) and reasoning.strip().lower() == "best-value":
        reasoning = None                               # consume the sentinel regardless of the outcome below
        if not _probe and not getattr(_resolve_guard, "on", False):
            import spendguard.manage.admission.admission_accessors as _bvg                 # imported OUTSIDE the try so the deliberate-stop except below
            #                                            can ALWAYS be evaluated (never a NameError on an import hiccup)
            try:
                from ... import best_value as _bv
                from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
                _bv_intent = intent or (_call_corpus_accessors.resolve_calls_current() or {}).get("intent") or sig
                # FLOOR-PRESERVING PIN — best-value must be floor-IMPROVING, never floor-LOWERING. The global DEFAULT
                # (advisor.default_reasoning=best-value, INHERITED by a call that pinned model= and never asked for a
                # swap) titrates EFFORT for the pinned model ONLY (pin_model=True) — it NEVER re-picks the model, and
                # never spends an extra recommend_models call to return a cold-intent "no pick" for that caller. Only
                # an EXPLICIT reasoning="best-value" delegates the model choice (pin_model=no_substitution). Either way
                # "no data yet" degrades to the caller's OWN model at a sane effort (a normal result), never to
                # "no pick -> no answer". (An explicit, UNPINNED best-value still infers an intent from the prompt.)
                _pick = _bv.select_model_effort(_bv_intent, model, pin_model=(no_substitution or not _bv_explicit),
                                                prompt=prompt, system=system)
            except _bvg.resolve_deliberate_stop_types():
                raise                                  # a spend refusal / deadline from the advisor PROPAGATES as a
                #                                        TYPED stop (a consumer can distinguish it) — NEVER swallowed to
                #                                        _pick=None and an empty result the gate intended to stop
            except Exception:
                _pick = None                           # any OTHER advisor hiccup -> degrade to the named model (floor-preserving)
            import sys as _sbv
            if _pick and _pick.get("model"):
                _cand = _pick["model"]
                # VISION-CAPABILITY GUARD: a best-value model SWAP on an images= call is allowed ONLY to a model the
                # catalog CONFIRMS accepts images. The pick is ranked on measured $/good and is NOT told images are
                # present, so on a vision intent whose measured pool ever included a text-only model it could pick one
                # that cannot see the image (a silent wrong answer). Keep the caller's (already-vision) model unless the
                # candidate is catalog-confirmed vision. An effort-only titration (_cand == model) is unaffected; a
                # non-vision call skips this entirely. `is not True` → keep on False OR None (unknown), never assume.
                _vision_block = False
                if images and _cand != model:
                    from ... import model_catalog as _mc_v
                    if _mc_v.vision_capable(_cand) is not True:
                        _vision_block = True
                if _vision_block:
                    print(f"[spendguard] best-value: keeping {model} for a vision call — candidate {_cand} is not "
                          f"catalog-confirmed vision-capable", file=_sbv.stderr)
                else:
                    _bv_from, _bv_why, _bv_effort = model, _pick.get("why"), _pick.get("effort")
                    model, reasoning, no_substitution = _cand, _pick.get("effort"), True
                    # warn_once, not print: this advisory fired on EVERY best-value call, so the lane-drain daemon
                    # wrote it ~once/call into its log (part of the 15MB lane-drain.log, 2026-10-08). Dedup is per
                    # distinct message, and the message carries the intent/models, so distinct intents still each show.
                    from ... import config as _cfgbv
                    _cfgbv.warn_once(f"[spendguard] {_bv_why} (was {_bv_from})")
            elif _pick is not None and _pick.get("why"):
                from ... import config as _cfgbv
                _cfgbv.warn_once(f"[spendguard] {_pick['why']}")           # honest no-pick: keep the named model (once)
    # PLAN-AXIS ADMISSION: billed-$ caps cannot see a $0 subscription call. A labelled, unpinned call is discretionary;
    # when its plan is capped/on paid overage, route only through the pre-confirmed semantic substitute registry. If
    # none is READY, refuse — never fail open onto the exhausted lane. Caller pins remain the hard contract above.
    _plan_redirect = None
    if (intent or sig) and not _caller_model_pin and not _probe and not images:
        import spendguard.manage.admission.admission_accessors as _pa
        _plan_redirect = _pa.resolve_decide(model, intent or sig, auth_over_quota=auth_over_quota,
                                            prompt=prompt, system=system)
        if _plan_redirect.get("action") == "refuse":
            from ... import config as _refused_config, routing_audit as _refused_audit
            from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
            _refused_call_id = _refused_config.uid()
            _refused_snapshot = _refused_audit.build_routing_snapshot(
                intent=intent or sig, plan_decision=_plan_redirect, best_value_pick=_pick)
            _call_corpus_accessors.resolve_calls_record_call(
                provider_for(model), model, "realtime", 0.0, latency=0.0, intent=intent or sig,
                effort=reasoning, outcome="refused", disposition="failed",
                disposition_reason=_plan_redirect["reason"], call_id=_refused_call_id,
                routing_snapshot=_refused_snapshot, request_schema=schema,
                request_max_tokens=max_tokens, request_decomposition=decomposition)
            return {"provider": provider_for(model), "model": model, "text": None, "parsed": None,
                    "in_tok": 0, "out_tok": 0, "cost": None, "latency": 0.0, "finish_reason": None,
                    "executor": None, "error_type": "PlanAdmissionRefused", "reason": "plan_exhausted",
                    "error": _plan_redirect["reason"], "plan_risk": _plan_redirect.get("risk"),
                    "call_id": _refused_call_id,
                    **({"substitution_notice": _successor_notice} if _successor_notice else {})}
        if _plan_redirect.get("action") == "redirect":
            if _successor_notice:
                return {"text": None, "error_type": "PlanAdmissionRefused", "reason": "successor_not_admitted",
                        "error": "The catalog successor was not admitted under the caller's plan policy.",
                        "substitution_notice": _successor_notice}
            model = _plan_redirect["model"]
            no_substitution = True
            _internal_pin = True
    _lane_drop_checked = aliases.pop("_lane_drop_checked", False)
    if _route and not _probe and not _lane_drop_checked and not getattr(_resolve_guard, "on", False):
        model, metered_only, _resolved_from, _resolution = _resolve_lane_drop_preflight(
            model, no_substitution, measurement, metered_only, allow_metered_fallback,
            _resolved_from, _resolution, intent=intent or sig)
    # ATTRIBUTION: a caller that passed a sig/intent but is NOT inside a `with _call_corpus_accessors.resolve_calls_context(...)` must still have
    # THIS call's ledger row tagged. gate._record_rt reads the THREAD-LOCAL intent, and sig= alone never set it — so a
    # metered call passing only sig= landed in '(none)' despite the tag, the exact gap the sig/intent alias claims to
    # close (a PAID call with no intent is invisible to advise/denylists/rollups). Set it for the dispatch and restore
    # the prior context EXACTLY afterwards, so it never leaks past this call. An ambient context intent WINS — the
    # caller's explicit `with _call_corpus_accessors.resolve_calls_context(...)` is never overridden — and a $0/lane call is tagged the same way.
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    _ctx_before, _retained_call_id = _begin_adapter_call_linkage(
        _call_corpus_accessors, aliases, _no_guard, _probe)
    from ... import routing_audit as _routing_audit
    _successor_notice = _successor_notice or (_ctx_before.get("routing_snapshot") or {}).get("substitution_notice")
    _routing_snapshot = _routing_audit.build_routing_snapshot(
            intent=intent or sig or _ctx_before.get("intent"),
            plan_decision=_plan_redirect,
            best_value_pick=_pick,
        )
    if _successor_notice:
        _routing_snapshot["substitution_notice"] = _successor_notice
    _call_corpus_accessors.resolve_calls_set_context(
        routing_snapshot=_routing_snapshot,
        request_schema=schema,
        request_max_tokens=max_tokens,
        request_decomposition=decomposition,
    )
    if sig and not _ctx_before.get("intent"):
        _call_corpus_accessors.resolve_calls_set_context(intent=sig)
    if measurement and not _ctx_before.get("measurement"):
        # mark the call-class as a MEASUREMENT so gate._record_rt records an explicit effort sentinel (never an
        # ambiguous NULL) when the model sent no reasoning_effort — restored with the rest of the context after.
        _call_corpus_accessors.resolve_calls_set_context(measurement=True)
    if not _ctx_before.get("who"):
        # Capture the REAL caller ON THIS ENTRY THREAD so it propagates (with intent) into every dispatch/daemon
        # worker below. A worker's own _call_corpus_accessors.resolve_calls_caller() cannot see the app frame across the thread boundary — it lands
        # None (post-trampoline-hardening) or the old threading.py:run — so the daemon boundaries' `ctx['who'] or
        # caller()` had no real frame to carry. Resolved here, where the app frame IS on the stack; a nested worker
        # re-entry resolves None and leaves the inherited who intact. Restored with the rest of the context after.
        _who_entry = _call_corpus_accessors.resolve_calls_caller()
        if _who_entry:
            _call_corpus_accessors.resolve_calls_set_context(who=_who_entry)
    if not _ctx_before.get("call_class"):
        if _probe:
            _call_corpus_accessors.resolve_calls_set_context(call_class="probe")
        elif str(sig or "").startswith("spendguard:"):
            # `spendguard:` is the explicit internal-intent protocol, not a semantic guess. Keep an enclosing workload
            # intent intact while stamping this nested meta dispatch on its independent attribution dimension.
            _call_corpus_accessors.resolve_calls_set_context(call_class="gate_internal")
    if _plan_redirect and _plan_redirect.get("action") == "redirect":
        _call_corpus_accessors.resolve_calls_set_context(requested_model=_plan_redirect["requested_model"],
                             redirect_reason=_plan_redirect["reason"], resolved_lane=_plan_redirect["lane"])
    elif _bv_from and model != _bv_from:
        _call_corpus_accessors.resolve_calls_set_context(requested_model=_bv_from, redirect_reason="best-value: " + str(_bv_why or "measured pick"),
                             resolved_lane=(_LANES.get(provider_for(model), (None,))[0]))
    elif _resolved_from and model != _resolved_from:
        _call_corpus_accessors.resolve_calls_set_context(requested_model=_resolved_from, redirect_reason="tier mapping: " + str(_resolution or "served id"),
                             resolved_lane=(_LANES.get(provider_for(model), (None,))[0]))
    # GOVERNED (opt-in `governed=True`, for a CONCURRENT fan) — enter the dispatch governor with the SAME
    # shed-to-metered + deadline-split policy vendor_call uses, via the shared dispatch.admit brain, so the two
    # entries can never drift. A saturated $0 lane SHEDS to its metered twin (lane-first, not a per-call metered
    # spill); a saturated METERED vendor (or no_metered_fallback) returns a TYPED deadline dict. Single calls omit
    # governed (no governor overhead). Never governs the internal _no_guard recursion — one slot per logical call.
    # ADMISSION — enter the dispatch governor (concurrency + RPM + TPM pacing) so this call cannot 429, via the ONE
    # shed-to-metered brain (dispatch.admit) that vendor_call and the governed fan share, so the entrances never drift.
    # TWO ways in:
    #   · governed=True — the explicit opt-in for a CONCURRENT fan: shed=True (a saturated $0 lane sheds to its paid
    #     twin for throughput).
    #   · MANAGED SERIAL (dispatch.manage_all, default ON) — a plain LABELLED call that is NOT already inside an outer
    #     dispatch slot (a bulk_delegate runner already acquired → dispatch.holding() → one admission per logical call,
    #     no double-take) and is not the _no_guard recursion / a probe. This is what closes the gap that let a serial
    #     caller — or a consumer's own thread pool — blow a provider's tokens/minute ceiling and 429. shed=False here:
    #     a lone call must NEVER be silently moved to the paid API to escape a busy lane (surprise spend) — it queues
    #     within its deadline, else returns a typed deadline dict. (_manage_all_enabled() is checked LAST — a config
    #     read — so unlabelled / held / probe / _no_guard calls short-circuit before paying for it.)
    from ... import dispatch
    _governed = bool(aliases.pop("governed", False))
    _conn_tries = aliases.pop("_conn_tries", None)      # UNIVERSAL connection-429 retransmit budget (the serial/managed
    _fallback_release_admission = aliases.pop("_fallback_release_admission", None)
    _handoff_owned_here = _fallback_release_admission is None
    _t_conn0 = aliases.pop("_t_conn0", None) or time.monotonic()   # twin of the fan re-admit loop); _t_conn0 bounds it by deadline
    _storm_deadline_at = aliases.pop("_storm_deadline_at", None)
    _adm = None
    # 4b — route an IMPLICIT concurrent fan (many independent labelled adapters.call at one vendor — the actual
    # 429-storm caller: honestreview's metered_only fan) through the shared storm coalescer so it gets the pace+batch
    # COMBO (pace the sustainable realtime share, divert the overflow to the ~half-price Batch API). ON by default
    # (SPENDGUARD_STORM_COALESCE=0 kills it). Four gates keep it correct:
    #   • metered_only — only metered calls route; the coalescer's realtime executor is metered, so routing a $0-LANE-
    #     eligible call would force it onto the paid API. Lane traffic stays on its lanes; a metered call is cost-SAFE
    #     (metered anyway) and its overflow is CHEAPER (batch).
    #   • _coalesce_eligible — the EXPLICIT fans (bulk_delegate/submit_storm) set this False: they are ALREADY governed
    #     against the storm by the dispatch connection-window (proven in realtime by test_connection_storm_reliability)
    #     AND have their own native Batch-API offload, so re-coalescing them would REPLACE a proven ~1s realtime path
    #     with a batch divert (minutes) — strictly worse. 4b is the net under the RAW fan only. (Distinct from _route,
    #     which bulk_delegate overloads for durable-record suppression — decoupled on purpose.)
    #   • _route=False — the coalescer's OWN realtime re-entry (recursion guard).
    #   • not _probe / not _no_guard / (intent or sig) — skip health probes, internal recursion, and unlabelled calls.
    # storm_route.route returns a result dict, or None when it declines (routing off / no known rate) → fall through.
    if (metered_only and _route and _coalesce_eligible and not _successor_notice and not _no_guard and not _probe and (intent or sig)
            and not _gen_knobs):   # a DETERMINISTIC measurement must never be storm-coalesced: the coalescer's
        #                            realtime/batch executor re-dispatches WITHOUT the gen knobs (they would silently
        #                            vanish) and a batch divert changes the call's conditions — exactly what a
        #                            reproducible A/B is controlling for. The knobs force the exact metered call below.
        from ... import storm_route as _sr
        _routed_result = _sr.route(model, prompt, intent or sig, system=system, reasoning=reasoning,
                                   schema=schema, timeout_s=timeout_s, retries=retries)
        if _routed_result is not None:
            _call_corpus_accessors._local.ctx = _ctx_before            # returning early — restore the caller's context exactly
            _routed_result["call_id"] = _routed_result.get("call_id") or _retained_call_id
            from ... import content_retention as _routed_content_retention
            _routed_content_retention.enqueue_governed_call_content(
                _routed_result.get("call_id"), prompt, system, dict(_routed_result))
            # A SUCCESS routes home. A coalescer ERROR ({text:None}/error set — e.g. a NO-REPLY) must NOT be returned as
            # a COMPLETED call: the coalescer already spent (its realtime leg and/or the batch divert BILLED), so
            # re-running it below would DOUBLE-SPEND — but returning it with no ledger record is the "failure recorded
            # NOWHERE" hole (and lets a caller miscount a NO-REPLY as a completed/empty answer). So RECORD it as a FAILED
            # outcome here (same forensic path as the tail of this function) and return it as the failure it is.
            if _routed_result.get("text") and not _routed_result.get("error"):
                return _routed_result                    # genuine success → home
            if not _no_guard and not _probe and _routed_result.get("error") and not _routed_result.get("_usage_recorded"):
                try:
                    from ... import vendor_call as _vcr
                    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
                    _oc_r, _ = _vcr._classify(_routed_result)
                    _call_corpus_accessors.resolve_calls_record_call(_routed_result.get("provider") or provider_for(model),
                                     _routed_result.get("model") or model, "realtime",
                                     float(_routed_result.get("cost") or 0.0), in_tok=_routed_result.get("in_tok") or 0,
                                     out_tok=_routed_result.get("out_tok"), latency=_routed_result.get("latency"),
                                     finish=_routed_result.get("finish_reason"), executor=_routed_result.get("executor"),
                                     effort=_routed_result.get("chosen_effort"), outcome=_oc_r,
                                     http_status=_routed_result.get("status_code"),
                                     provider_error=_routed_result.get("provider_error"),
                                     retry_after=_routed_result.get("retry_after"), attempts=_routed_result.get("attempts"),
                                     disposition="failed", disposition_reason=_routed_result.get("error_type"),
                                     fell_from=_routed_result.get("fell_from"), call_id=_routed_result.get("call_id"))
                except Exception:
                    pass
            return _routed_result                        # the error is now RECORDED + surfaced — never a silent completed call
    _managed = (not _governed and not _no_guard and not _probe and bool(intent or sig)
                and not dispatch.holding() and _manage_all_enabled())
    if (_governed or _managed) and not _no_guard:
        _gprov = provider_for(model)
        _gov_dl = float(timeout_s) if timeout_s else (deadline_for(
            model, intent=intent or sig, in_chars=len(prompt or ""), default_s=LANE_MIN_TIMEOUT_S)[0] or LANE_MIN_TIMEOUT_S)
        _adm = dispatch.admit(_gprov, model, _gov_dl, no_metered_fallback=no_metered_fallback,
                              est_tokens=_est_call_tokens(prompt, system, max_tokens, model=model, intent=intent or sig),
                              shed=False,                     # busy free lanes wait; only recovery may authorize paid
                              skip_lane=bool(metered_only))   # per-intent output, so OTPM isn't under-counted. metered_only → pace on the vendor RPM/TPM
        if not _adm.ok:
            _call_corpus_accessors._local.ctx = _ctx_before
            return {"provider": _gprov, "model": model, "text": None, "parsed": None, "in_tok": 0, "out_tok": 0,
                    "cost": None, "latency": 0.0, "finish_reason": None, "truncated": None, "executor": None,
                    "max_tokens_used": None, "substituted_from": None,
                    "error": f"dispatch {_adm.refusal_kind} ({'governed' if _governed else 'managed'}): {_adm.error}"}
        if _adm.shed:
            _shed_lane = _LANES.get(_gprov, (None, None))[0]
            try:
                _raise_no_metered_fallback_refusal(_shed_lane, "lane admission shed", model, allow_metered_fallback, intent=intent or sig)
            except BaseException:
                _adm.release()
                _call_corpus_accessors._local.ctx = _ctx_before
                raise
            metered_only = True
    # ROUTE-THROUGH-QUEUE (advisor.route_through_queue, default OFF, DORMANT): record every LABELLED synchronous call
    # durably (a leased row = observability + crash-recovery + priority/SLA metadata) and run it via its NORMAL path —
    # model + lane preference UNCHANGED (this RECORDS + manages the call, it does not re-execute it). Not for the
    # internal _no_guard recursion, a probe, an UNLABELLED call, or a call already inside a routed record (_route_guard
    # → one row per logical call, no double-record and no loop). A deliberate stop from the durable write (ledger lock /
    # refusal) PROPAGATES; a non-deliberate open failure → run UNRECORDED (the queue never gates a caller's result).
    # `_route=False` (an EXPLICIT opt-out) also suppresses the durable record — the caller is ALREADY a governed
    # queue row (lane_queue.drain/submit run the leased rows through bulk_delegate, whose per-task adapters.call
    # would otherwise open a SECOND row for work that is already queued). Same one-row-per-logical-call guarantee as
    # the _route_guard re-entry check, but explicit + thread-safe across bulk_delegate's nested hedge threads (a
    # thread-local set in the worker never reaches the hedge's sub-threads; an explicit flag does).
    _routed = (_route and (intent or sig) and not _no_guard and not _probe
               and not getattr(_route_guard, "on", False) and _route_through_queue_enabled())
    _qrid = None
    _queue_clock = None
    _queue_admission_token = None
    r = None
    _fallback_release_admission = _fallback_release_admission or _FallbackAdmissionHandoff(_adm)
    if _routed:
        _route_guard.on = True
    try:
        if _routed:
            from ... import lane_queue as _route_lq
            _qrid = _route_lq.record_open(intent or sig, prompt, lease_s=timeout_s)
        if _execution_accessors.bulk_fan_admission_context.get() is None:
            from ...manage.routing import FanAdmissionClock
            _queue_bound = float(timeout_s or LANE_MIN_TIMEOUT_S)
            # _queue_bound limits the wait for admission. Warm daemons then wait on this clock and not on the
            # executor's `timeout`, so a stated timeout becomes, at admission, the deadline the selected lane applied.
            _call_deadline = _applied_deadline_context.get()
            _queue_row = ({"id": _qrid, "worker": _qrid.worker, "lease_until": _qrid.lease_until}
                          if _qrid is not None else None)

            def _admit_routed_row(_index):
                # The lease lasts as long as the call may run, so no reclaim can take the row from a live call.
                _longest = max(_queue_bound, _selected_lane_deadline_s(_call_deadline) or 0.0)
                return _route_lq.admit_queue_owned_row(
                    _queue_row, execution_s=_queue_clock.task_deadlines(_qrid).graced_budget(_longest))

            _queue_clock = FanAdmissionClock([_qrid], admission_bound=_queue_bound,
                execution_bound=_queue_bound, monotonic=time.monotonic,
                admission_callback=_admit_routed_row if _queue_row is not None else None)
            _queue_admission_token = _execution_accessors.bulk_fan_admission_context.set(
                (_queue_clock.admission_deadline, lambda: _queue_clock.record_fan_admission(
                    _qrid, execution_bound=(_selected_lane_deadline_s(_call_deadline)
                                            if _call_deadline is not None and _call_deadline["caller_stated"] else None)),
                 _queue_clock.task_deadlines(_qrid), bool(_routed)))
        try:
            # Preserve the metered transport timeout contract when no lane can run.
            if _caller_deadline_at is not None and not images and not metered_only:
                _deadline_lane = _LANES.get(provider_for(model), (None, None))[0]
                _deadline_executor = executor.strip().lower() if executor is not None else _executor()
                if _deadline_lane and _deadline_executor in ("pool", _deadline_lane):
                    timeout_s = max(0.0, _caller_deadline_at - time.monotonic())
            if _storm_deadline_at is not None:
                _storm_remaining = _storm_deadline_at - time.monotonic()
                timeout_s = min(timeout_s, _storm_remaining) if timeout_s is not None else _storm_remaining
                if timeout_s <= 0:
                    r = {"text": None, "error": "storm caller deadline exhausted during admission",
                         "error_type": "StormDeadlineExceeded", "status_code": None}
                    return r
            if not _no_guard:
                r = _call_guarded(model, prompt, max_tokens=max_tokens, system=system, reasoning=reasoning,
                                  schema=schema, timeout_s=timeout_s, sig=sig, retries=retries,
                                  no_metered_fallback=no_metered_fallback, images=images, _no_sub=no_substitution,
                                  metered_only=metered_only, _probe=_probe, _internal_pin=_internal_pin,
                                  executor=executor,
                                  temperature=temperature, top_p=top_p, seed=seed, intent=intent,
                                  auth_over_quota=auth_over_quota, allow_metered_fallback=allow_metered_fallback,
                                  _lane_drop_checked=True,
                                  _fallback_release_admission=_fallback_release_admission,
                                  _successor_defer=not _probe)
            else:
                r = _call_once(model, prompt, max_tokens=max_tokens, system=system, reasoning=reasoning,
                               schema=schema, timeout_s=timeout_s, no_metered_fallback=no_metered_fallback, images=images,
                               _no_sub=no_substitution, _skip_lane=metered_only, _internal_pin=_internal_pin,
                               executor=executor,
                               temperature=temperature, top_p=top_p, seed=seed, intent=intent,
                               auth_over_quota=auth_over_quota, allow_metered_fallback=allow_metered_fallback,
                               _fallback_release_admission=_fallback_release_admission,
                               _successor_defer=_successor_defer)   # metered_only=True → skip the lane
        finally:
            _finish_adapter_call_handoff(_fallback_release_admission, _handoff_owned_here,
                                         _call_corpus_accessors, _ctx_before, _adm)
    finally:
        if _queue_admission_token is not None:
            _execution_accessors.bulk_fan_admission_context.reset(_queue_admission_token)
        if _routed:
            _route_guard.on = False             # always clear the re-entry guard (even if record_open raised a stop)
            if _qrid is not None:
                from ... import lane_queue as _route_lq2
                _route_lq2.record_close(_qrid, r if isinstance(r, dict) else _raised_call_result())
    if not _no_guard and not _probe and isinstance(r, dict):
        from . import vendor_call as _successor_vendor
        if _successor_vendor.is_model_not_found_result(r):
            _retry_provider = provider_for(model)
            _retry_raw = model.split(":", 1)[-1]
            _retry_lane = _LANES.get(_retry_provider, (None,))[0]
            _retry_executor = executor.strip().lower() if executor is not None else _executor()
            if metered_only or images or _retry_executor not in ("pool", _retry_lane):
                _retry_lane = None
            if _successor_notice:
                r["substitution_notice"] = _successor_notice
            _retry_id = _successor_vendor.resolve_request_successor(
                _retry_provider, _retry_raw, r, rejected=r.copy(), lane=_retry_lane, reasoning=reasoning,
                kind="chat")
            _retry_notice = r.get("substitution_notice")
            if _retry_id != _retry_raw and not _successor_notice:
                return call(f"{_retry_provider}:{_retry_id}", prompt, max_tokens=max_tokens, system=system,
                            reasoning=reasoning, schema=schema, timeout_s=timeout_s, sig=sig, intent=intent,
                            retries=retries, no_metered_fallback=no_metered_fallback, images=images,
                            no_substitution=no_substitution, measurement=measurement, metered_only=metered_only,
                            executor=executor, base_fallback=base_fallback, _route=_route,
                            _internal_pin=_internal_pin, temperature=temperature, top_p=top_p, seed=seed,
                            soft_deadline_s=soft_deadline_s, auth_over_quota=auth_over_quota,
                            decomposition=decomposition, allow_metered_fallback=allow_metered_fallback,
                            governed=_governed, _successor_notice=_retry_notice)
    # TIER-3 — PROVIDER BASE-MODEL FALLBACK (the last hop of lane->metered->base). When the chosen model's whole
    # lane->metered attempt STILL errored on an AVAILABILITY failure, retry the SAME provider's RELIABLE BASE model so
    # the call yields SOME answer instead of an error — clearly LABELLED. base_fallback is default-ON (resolved above),
    # OFF for a pinned/measurement call (no_substitution / metered_only) and a probe; an explicit caller value wins.
    # It fires ONLY on an availability error, NOT on a TRUNCATION: a truncated reply means the model WAS reached and
    # its answer was too long — a base model cannot fix output size, and swapping would corrupt the "surfaced as
    # text=None, in ONE attempt" contract (a jumbo reply must stay text=None, not silently become a base answer).
    # Config/catalog-gated (no provider_base -> no-op), billing-gated (no_metered_fallback -> skip), recursion-guarded
    # (the base retry passes base_fallback=False), and only on the NORMAL path (never the internal _no_guard recursion).
    # UNIVERSAL RATE-LIMIT RETRANSMIT — the serial/managed twin of the fan's re-admit loop. ANY 429/529 means the dynamic
    # window just backed off (in _call_guarded); re-admit FRESH under the tightened window (and any learned Retry-After
    # cool) and retry, bounded by the caller's deadline, so a serial call gets its result instead of surfacing the 429.
    # Never the _no_guard recursion or a probe, and NOT inside a fan's slot (dispatch.holding() → the fan re-admits
    # itself). A rate-limit is NOT an availability failure, so it is handled HERE and excluded from base-fallback below
    # (the base model shares the same account limits).
    _already_admitted = ((_queue_clock is not None and _queue_clock.admitted_at(_qrid) is not None)
                         or _adapter_provider_already_admitted())
    if (not _already_admitted and isinstance(r, dict) and r.get("status_code") in (429, 529)
            and not r.get("_usage_recorded") and not _no_guard and not _probe and not dispatch.holding()):
        from ... import config as _cfgm
        _ct = _conn_tries if _conn_tries is not None else int(_cfgm._cfg_get("dispatch", "conn_retry_max", 8))
        if _ct > 0 and (not timeout_s or (time.monotonic() - _t_conn0) < float(timeout_s)):
            return call(model, prompt, max_tokens=max_tokens, system=system, reasoning=reasoning, schema=schema,
                        timeout_s=timeout_s, sig=sig, intent=intent, retries=retries, files=files,
                        no_metered_fallback=no_metered_fallback, images=images, no_substitution=no_substitution,
                        metered_only=metered_only, base_fallback=base_fallback, _route=_route,
                        measurement=measurement, temperature=temperature, top_p=top_p, seed=seed,  # carry the
                        soft_deadline_s=soft_deadline_s,
                        #   measurement contract + its determinism knobs across a 429 retransmit (else the retry would
                        #   drop them — silently nondeterministic — and trip the production-refusal gate on re-entry)
                        governed=_governed, _conn_tries=_ct - 1, _t_conn0=_t_conn0,
                        _successor_notice=_successor_notice,
                        _storm_deadline_at=_storm_deadline_at, **aliases)
        import sys as _sysc   # budget/deadline spent with the 429 UNCLEARED → SIGNAL it (never a silent drop), then surface
        print(f"[spendguard] connection rate-limit on {model} NOT cleared within the retransmit budget "
              f"(tries_left={_ct}, elapsed={time.monotonic() - _t_conn0:.0f}s / deadline {timeout_s}) — surfacing the 429; "
              f"raise dispatch.conn_retry_max or the deadline.", file=_sysc.stderr)
    if base_fallback and not _already_admitted and not _no_guard and not no_metered_fallback \
            and _adapter_error_allows_base_fallback(r):
        _bprov = provider_for(model)
        _base = provider_base_model(_bprov)
        if _base and _base != model and f"{_bprov}:{_base}" != model:
            _base_target = f"{_bprov}:{_base}"
            with _call_corpus_accessors.resolve_calls_redirect_context(model, f"tier-3 base fallback: {model} unavailable",
                                           _LANES.get(_bprov, ("api",))[0]):
                _rb = call(_base_target, prompt, max_tokens=max_tokens, system=system, reasoning=reasoning,
                           schema=schema, timeout_s=timeout_s, sig=sig, no_substitution=True, base_fallback=False,
                           no_metered_fallback=no_metered_fallback, allow_metered_fallback=allow_metered_fallback)
            if isinstance(_rb, dict) and _rb.get("text") and not _rb.get("error"):
                r = {**_rb, "substituted_from": model, "substitution": f"tier-3 base fallback: {model} unavailable",
                     "base_fallback": True}
    # BEST-VALUE PROVENANCE — record what the caller WOULD have run (the baseline) vs what best-value chose, so the
    # saving/decision booking downstream can price the counterfactual. Stamped only when best-value actually changed
    # the target; never overwrites a lane/bandit substituted_from already present. requested_effort is None (the
    # sentinel baseline is the named model at its DEFAULT effort); chosen_effort is the titrated pick.
    if _bv_from and isinstance(r, dict):
        r = {**r, "substituted_from": r.get("substituted_from") or _bv_from,
             "substitution": r.get("substitution") or _bv_why, "best_value": True,
             "requested_effort": None, "chosen_effort": _bv_effort}
    if _plan_redirect and _plan_redirect.get("action") == "redirect" and isinstance(r, dict):
        r = {**r, "substituted_from": r.get("substituted_from") or _plan_redirect["requested_model"],
             "substitution": r.get("substitution") or _plan_redirect["reason"],
             "decision_reason_class": _plan_redirect.get("reason_class"),
             "resolved_lane": r.get("resolved_lane") or _plan_redirect["lane"]}
    # `billed` (cost>0) is NOT "served by the metered API": a per-token key LANE (e.g. zai-coding) costs while still
    # being lane-served, so a caller proving refuse_billed/$0 via `billed` gets false positives. This is the field to
    # reach for instead — the metered provider API served it (a lane miss fell through, or there was no lane): executor
    # 'api'/'api-fallback', or (defensively) a cost with no lane executor recorded.
    if isinstance(r, dict):
        if _successor_notice:
            r["substitution_notice"] = _successor_notice
            from . import vendor_call as _successor_vendor
            _successor_vendor.warn_successor_substitution(_successor_notice)
        if not _no_guard and not _probe:
            r["call_id"] = r.get("call_id") or _retained_call_id
        _book_substitution(r)   # linked call_id is now present; book the value proof + learner evidence
        if _model_defaulted:
            r["model_defaulted"] = True
            r["model_default_reason"] = _model_default_reason or "best-value routing chose the model"
        if soft_deadline_s is not None:
            r["stall_outcome"] = "produced_tokens_ran"
            r["zero_billable_cancel_feasible"] = False
        if _resolved_from:                            # TRANSPARENCY: the caller asked for one id and a served one
            r["resolved_from"] = _resolved_from       # answered — surface BOTH, so the swap is auditable, never silent
            r["resolution"] = _resolution
        _ex = r.get("executor")
        r["served_by_metered_api"] = _ex in ("api", "api-fallback") or (not _ex and bool(r.get("cost")))
        _warn_once_if_substituted(r)                   # a NAMED model silently swapped → loud once (measurement footgun)
        # STRUCTURED OUTPUT: when a schema was requested, surface the DECODED object alongside `text` (provenance
        # kept — purely additive), so N consumers don't each re-json.loads + reinvent a salvage; the shape gate
        # already parsed this body. `parsed` is the object, or None if it did not decode (undecodable → the caller
        # sees None, not the silent-nothing that reads as "the model had little to say").
        if schema is not None and r.get("text") and not r.get("error"):
            try:
                from ... import output_contract as _oc
                _obj, _ = _oc._as_obj(r["text"])
                r["parsed"] = _obj if isinstance(_obj, (dict, list)) else None
            except Exception:
                r["parsed"] = None
        # CORPUS CAPTURE (opt-in, callio.capture_live): record this WORKLOAD call's prompt+output into the call_io
        # replay corpus, so bakeoff / effort-titrate / advise good% have real tasks to sample WITHOUT a batch to
        # fetch — the path that unblocks measuring realtime/lane-only intents (an estate whose work never became a
        # provider batch had no bodies for fetch-io to recover). OUTER call only (not the _no_guard recursion, so one
        # capture per call), never a probe, only a SERVED (no-error) call. capture_live is opt-in, workload-only,
        # bounded, LOUD where it stops, and NEVER raises into the call.
        if not _no_guard and not _probe and not r.get("error"):
            from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
            # INTENT resolution MUST match the cost-attribution intent that advise / bakeoff / effort-titrate key
            # on: the _call_corpus_accessors.resolve_calls_context intent FIRST, `sig` only as a fallback — identical to `_eff_intent` in
            # _call_guarded. The reverse (sig-first) recorded a caller that sets BOTH — e.g. honestreview's judge
            # (sig='probe:mutation-router' inside _call_corpus_accessors.resolve_calls_context(intent='honestreview:mutation-router')) — under the
            # sig, so its captured prompts were invisible to a bakeoff/titration on the real intent. That is the
            # "realtime intent never becomes seedable" bug: capture landed under a name nothing queries.
            _cap_intent = (_call_corpus_accessors.resolve_calls_current() or {}).get("intent") or sig
            _call_corpus_accessors.resolve_capture_live(_cap_intent, r.get("provider") or "",
                                r.get("model") or model, prompt, r.get("text"),
                                in_tok=r.get("in_tok"), out_tok=r.get("out_tok"),
                                system=system, req_schema=schema, req_max_tokens=max_tokens,
                                finish_reason=r.get("finish_reason"), effort=r.get("chosen_effort"))
        # FORENSIC — record EVERY FAILED outcome on the ledger. The success path already records (gate._record_rt /
        # the subscription writer); a FAILURE reached the caller as {error} and, until now, was recorded NOWHERE — the
        # exact hole that made a week of "what is going on" unanswerable. adapters.call is the ONE function every
        # provider call passes through (metered, lane, fallback, direct, and vendor_call routes through here too), so a
        # failure recorded HERE is captured no matter the path. Reuses vendor_call._classify — ONE outcome vocabulary,
        # never a second taxonomy that could drift. OUTER call only (not the _no_guard recursion or a probe, mirroring
        # capture_live above), metadata only (no prompt/output body), and it NEVER raises into the call.
        if not _no_guard and not _probe and r.get("error") and not (r.get("_lane_failure_recorded") or r.get("_usage_recorded")):
            try:
                from ... import vendor_call as _vc
                from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
                _oc, _ = _vc._classify(r)
                _call_corpus_accessors.resolve_calls_record_call(r.get("provider") or provider_for(model), r.get("model") or model, "realtime",
                                float(r.get("cost") or 0.0), in_tok=r.get("in_tok") or 0,
                                out_tok=r.get("out_tok"), latency=r.get("latency"),
                                finish=r.get("finish_reason"), executor=r.get("executor"),
                                effort=r.get("chosen_effort"), outcome=_oc, http_status=r.get("status_code"),
                                provider_error=r.get("provider_error"), retry_after=r.get("retry_after"),
                                attempts=r.get("attempts"), disposition="failed", fell_from=r.get("fell_from"),
                                call_id=r.get("call_id"))
            except Exception:
                pass
        if not _no_guard and not _probe:
            from ... import content_retention as _content_retention
            _content_retention.enqueue_governed_call_content(
                r.get("call_id"), prompt, system, dict(r))
    if (not _no_guard and intent and isinstance(r, dict) and r.get("lane_recovery") and not r.get("_usage_recorded")
            and (r.get("error") or not (r.get("text") or "").strip())):
        if r.get("reason") == "dispatch_saturated":
            refusal = _admission_refusal_errors.SpendGateRefused(r.get("error") or "lane dispatch saturated")
            refusal.reason = "dispatch_saturated"
            raise refusal
        from ... import lane_recovery as _refusal_recovery
        from . import vendor_call as _refusal_vendor
        _reason = r.get("fell_reason") or _refusal_recovery.classify_lane_failure(r)
        _refusal_vendor._record_lane_metering_transition(
            r.get("fell_from") or r.get("executor"), f"miss:{_reason}", model,
            lane_error=r.get("_lane_failure_error") or r.get("error"),
            retry_after=r.get("_lane_failure_retry_after", r.get("retry_after_s")),
            causes=r.get("_lane_failure_causes"), intent=intent, attempt_recorded=True,
            recovery_detail=(f"same-provider metered recovery failed: {r.get('error')}"
                             if r.get("fell_from") else None))
    return r


def vision(model, prompt, images, *, schema=None, system=None, sig=None, reasoning=None,
           max_tokens=None, timeout_s=None, retries=2, no_metered_fallback=False, no_substitution=False):
    """Run one VISION prompt (image(s) + text) against a vision-capable model — the explicit, discoverable entry
    for what `call(images=…)` does, so a vision request is never accidentally sent as a text call.

    WHY A NAMED ENTRY. Vision has one non-obvious rule: the subscription LANES are text-only print-mode CLIs
    (agy/codex/claude-code) with NO image channel, so a vision call must ride the metered API. `call` already does
    this — an `images=` argument skips the lane by construction (executor='api') and prices each image by PIXELS
    (content_tokens), not the text tokenizer. But that lived as one kwarg on a long signature, easy to miss: a
    caller who did not find it embedded the image elsewhere, the request rode a text lane, and the CLI cold-400'd
    or returned an empty/garbled reply. This entry makes the capability impossible to miss and REFUSES to silently
    degrade — `images` is required and must be non-empty (a vision call with no image is a bug, not a text call).
    Each image is a file PATH or a data: URL. NB: `no_substitution` does NOT route a call to the API — only
    `images` skips the lane; that mix-up (no_substitution as a vision fix) is why this entry exists.

    SCHEMA. Pass `schema` for structured output. A schema the vendor cannot express is sent in the prompt and
    checked locally against the full caller contract.

    Returns the same result dict as `call` (executor='api'); raises ONLY the empty-images guard."""
    imgs = list(images or [])
    if not imgs:
        raise ValueError(
            "vision(images=…) requires at least one image (a file path or data: URL). A vision call with no image "
            "would silently become a TEXT call routed to a text-only lane — the exact failure this entry prevents. "
            "Use adapters.call(...) for a text-only prompt.")
    return call(model, prompt, images=imgs, schema=schema, system=system, sig=sig, reasoning=reasoning,
                max_tokens=max_tokens, timeout_s=timeout_s, retries=retries,
                no_metered_fallback=no_metered_fallback, no_substitution=no_substitution)


def _model_is_routable(model_id):
    """True iff a registered provider adapter can route this model id — i.e. ``provider_for`` resolves it. A catalog
    model whose provider has NO registered adapter (tracked for pricing/attribution only, e.g. a provider spendguard
    prices but has no SDK binding for) is priced yet UNCALLABLE: choosing it for an unnamed call crashes at dispatch
    (`provider_for` raises). This is a lookup against the provider registry — parsing, never a judgement about meaning."""
    try:
        provider_for(model_id)
        return True
    except ValueError:
        return False


def _chat_default_declared_usable(declared, records, embedding_ids):
    """True iff the DECLARED default names a priced, routable CHAT model in this catalog — the SAME predicate the
    cheapest-row scan applies to its candidates, so 'the declared model is usable' and 'the scan would admit it'
    can never drift into two different answers."""
    for record_id, record in records.items():
        if declared != record_id and declared != (record.get("metered_id") or record_id):
            continue
        capabilities = record.get("capabilities") or {}
        return (capabilities.get("mode") == "chat" and declared not in embedding_ids
                and (record.get("price") or {}).get("in_") is not None
                and _model_is_routable(declared))
    return False


def _chat_default_model_resolution():
    """(model_id, reason) — the chat model for an unnamed call, and WHY that model serves it (the reason rides the
    result's ``model_default_reason`` so the caller is always told which model was used and why).

    The DECLARED ``advisor.default_model`` — env SPENDGUARD_DEFAULT_MODEL > config.json advisor.default_model > the
    schema's built-in default (config.UNNAMED_CALL_DEFAULT_MODEL) — wins when it names a priced, routable CHAT model
    in the catalog. When the declared model is NOT usable on this host, the existing behaviour for an unusable model
    applies UNCHANGED: the CATALOG's cheapest priced chat model THAT SPENDGUARD CAN ROUTE, with a one-time warning
    naming the declared id that was passed over. Catalog prices denote direct metered APIs, so every candidate is
    metered-capable and no $0 lane is ever returned here — an unnamed call made under ``metered_only=True`` is
    satisfied by construction, which is why the caller forwards no flag. Routability is an extra, non-negotiable
    filter: a priced chat model on a provider with no registered adapter (attribution-only, e.g. typesafe/jev) is
    tracked for pricing but cannot actually be called, so it must never be the default — otherwise the cheapest such
    model silently wins and `provider_for` crashes the call it was chosen for. A broken/empty catalog is NOT papered
    over with a hardcoded id: catalog errors propagate, and no usable declared model with an absent priced
    *routable* chat model raises ModelSelectionContractRefused (a deliberate SpendGateRefused, never a silent
    fallback) so a broken pricing/routing SSOT is loud rather than masking a model nobody chose."""
    from spendguard.store.configuration import declared_setting_value
    declared = declared_setting_value("advisor", "default_model")
    from ... import model_catalog
    records = model_catalog.catalog_offered_records(model_catalog.all_records())
    embedding_ids = {model_id for _provider, model_id in model_catalog.embedding_models(None)}
    if declared and _chat_default_declared_usable(declared, records, embedding_ids):
        return declared, "declared advisor.default_model"
    rows = []
    for record_id, record in records.items():
        capabilities = record.get("capabilities") or {}
        model_id = record.get("metered_id") or record_id
        price_in = (record.get("price") or {}).get("in_")
        if (capabilities.get("mode") == "chat" and model_id not in embedding_ids and price_in is not None
                and _model_is_routable(model_id)):
            rows.append(((record.get("availability") or {}).get("state") != "current", price_in, model_id))
    if not rows:
        from spendguard.manage.admission.spend_refusal_error import ModelSelectionContractRefused
        raise ModelSelectionContractRefused(
            "no priced, routable chat model in the model catalog and the declared advisor.default_model "
            f"({declared!r}) is not usable on this host — cannot choose a default for an unnamed call (a priced "
            "chat model whose provider has no registered adapter is attribution-only and uncallable). Set "
            "advisor.default_model to a priced, routable chat model or repair the model catalog (the pricing SSOT).")
    rows.sort(key=lambda row: (row[0], row[1], str(row[2])))
    chosen = rows[0][2]
    if not declared:
        return chosen, "the catalog's cheapest priced routable chat model"
    config.warn_once(
        f"[spendguard] the declared advisor.default_model ({declared!r}) is not a priced, routable chat model on "
        f"this host — unnamed calls are served by {chosen}, the catalog's cheapest priced routable chat model. "
        "Fix advisor.default_model or repair the model catalog (the pricing SSOT).")
    return chosen, (f"declared advisor.default_model {declared!r} is not usable on this host; fell back to the "
                    "catalog's cheapest priced routable chat model")


def _chat_default_model():
    """The chat model for an unnamed call — the id half of _chat_default_model_resolution (which see for the
    contract)."""
    return _chat_default_model_resolution()[0]


class _CallDeadline(TimeoutError):
    """The WALL-CLOCK deadline fired on an OpenAI-compat generation. A distinct type so the retry ladder re-raises
    it (a timeout is not a bad parameter to drop) and the caller reads it as a deadline, not a transport fault.
    Subclasses TimeoutError so vendor_call's deadline classification recognises it."""


def _exc_detail(e):
    """(http_status, provider_error, retry_after) from a provider SDK exception. STRUCTURED signals only — an HTTP
    status code, the response BODY, and the Retry-After header — never message prose. All best-effort → None when
    absent; vendor_call uses http_status to tell a 429/529 OVERLOAD (retry) from a 400/413 PAYLOAD_REJECTED (do
    not), and honestreview logs provider_error (the real reason lives in the body, not the one-line str(e))."""
    resp = getattr(e, "response", None)
    status = getattr(e, "status_code", None)
    if status is None and resp is not None:
        status = getattr(resp, "status_code", None)
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    body = getattr(e, "body", None)
    if body is not None and not isinstance(body, str):
        try:
            body = json.dumps(body, default=str)
        except Exception:
            body = str(body)
    if body is None and resp is not None:
        try:
            body = resp.text
        except Exception:
            body = None
    retry_after = None
    if resp is not None:
        try:
            retry_after = resp.headers.get("retry-after")
        except Exception:
            retry_after = None
    if body is None:
        # Only structured vendor codes in this text are consumed by the model-error parser.
        body = str(e)
    return status, body, retry_after


def _ratelimit_from_resp(resp):
    """(tpm, rpm) — the vendor's REAL per-minute ceilings, parsed from a provider response's rate-limit headers:
    OpenAI `x-ratelimit-limit-tokens` / `x-ratelimit-limit-requests`, Anthropic `anthropic-ratelimit-tokens-limit` /
    `anthropic-ratelimit-requests-limit` (both are per-minute). Present on a 429, so a single rate-limited call TEACHES
    the governor its limit (dispatch.learn_rate_limit) and the first 429 is the last. Parsing a fixed-format header
    into an int — NOT a meaning judgement. None for a field the provider did not send (or no headers at all)."""
    try:
        h = resp.headers
    except Exception:
        return None, None

    def _i(name):
        try:
            v = h.get(name)
            return int(str(v).strip()) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None

    tpm = _i("x-ratelimit-limit-tokens") or _i("anthropic-ratelimit-tokens-limit")
    rpm = _i("x-ratelimit-limit-requests") or _i("anthropic-ratelimit-requests-limit")
    return tpm, rpm


def _learn_success_limits(provider, resp):
    """Teach the governor a vendor's limit from a SUCCESSFUL response's rate-limit headers — the limit rides
    x-ratelimit-limit-* / anthropic-ratelimit-*-limit on EVERY response, not only the 429, so a vendor is paced BEFORE
    it ever 429s (dispatch.learn persists once per (vendor, limit) — see its change-guard — so this is memory-cheap on
    repeat calls). NEVER loses a paid response to a learning hiccup: a deliberate stop still propagates (it cannot
    arise from the learned-limits JSON writer), any other error is swallowed."""
    try:
        _tpm, _rpm = _ratelimit_from_resp(resp)
        if _tpm or _rpm:
            from ... import dispatch as _d
            _d.learn_rate_limit(provider, tpm=_tpm, rpm=_rpm, source="success-header")
    except Exception as _e:
        import spendguard.manage.admission.admission_accessors as _g
        if _g.resolve_is_deliberate_stop(_e):
            raise
        # else: a successful, PAID response is never discarded for a best-effort side-effect


def _exc_cause(e):
    """The underlying CAUSE chain behind a wrapped SDK exception (`__cause__` / `__context__`), as
    'Type: msg ← Type: msg'. The SDKs wrap a transport failure in a generic APIConnectionError whose str() is
    just 'Connection error.' — the REAL reason (an httpx ConnectTimeout, a DNS failure, a read timeout, a proxy
    refusal) lives in `__cause__`, which _exc_detail cannot see because a transport error carries no `response`
    to read a status/body from. Surfacing it is the difference between a caller told 'Connection error.' and one
    told 'ConnectTimeout: timed out' — the whole point of being transparent to spendguard's consumers. Returns
    None when there is no distinct cause."""
    parts, seen, cur = [], set(), (getattr(e, "__cause__", None) or getattr(e, "__context__", None))
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        msg = str(cur).strip()
        parts.append(type(cur).__name__ + (f": {msg}" if msg else ""))
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return " ← ".join(parts) or None


def _exception_origin_frame(e):
    """Innermost application/SDK frame for a returned exception, preserved as diagnosable evidence."""
    import traceback
    frames = traceback.extract_tb(e.__traceback__)
    if not frames:
        return None
    frame = frames[-1]
    return f"{frame.filename}:{frame.lineno} in {frame.name}"


HTTP_CLIENT_ERROR_STATUS_MIN = 400
HTTP_PROVIDER_THROTTLE_STATUS = 429
HTTP_SERVER_ERROR_STATUS_MIN = 500
FAILURE_KIND_CLIENT_BUG = "client_bug"


def _exception_failure_kind(e, status_code):
    """Classify health failure from structural evidence only.

    Fault is attributed only from transport-vs-response and HTTP status range; frame ownership is not a fault signal
    because a statusless raise can originate from provider-caused malformed output or client-caused bad input and the
    frame cannot tell them apart.
    """
    transport_types = [ConnectionError, TimeoutError]
    for module_name, class_names in (
        ("httpx", ("TransportError", "TimeoutException")),
        ("anthropic", ("APIConnectionError", "APITimeoutError")),
        ("openai", ("APIConnectionError", "APITimeoutError")),
    ):
        try:
            module = __import__(module_name)
            transport_types.extend(cls for name in class_names if isinstance((cls := getattr(module, name, None)), type))
        except ImportError:
            pass
    seen, current = set(), e
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, tuple(transport_types)):
            return "provider_unreachable"
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    if status_code is not None:
        if status_code >= HTTP_SERVER_ERROR_STATUS_MIN:
            return "provider_error"
        if status_code == HTTP_PROVIDER_THROTTLE_STATUS:
            return "provider_error"
        if status_code >= HTTP_CLIENT_ERROR_STATUS_MIN:
            return FAILURE_KIND_CLIENT_BUG
        return "indeterminate"
    return "indeterminate"


def _media_type_of(path, raw):
    """image/<fmt> from the file's MAGIC BYTES (fixed signatures), falling back to the extension — a known-format
    parse, not a judgement about content."""
    if raw[:8].startswith(b"\x89PNG"):
        return "image/png"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    ext = str(path).rsplit(".", 1)[-1].lower()
    return {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
            "gif": "image/gif", "webp": "image/webp"}.get(ext, "image/png")


def _load_image(img):
    """One image → {data_uri, media_type, b64, w, h} from a file PATH or a data: URL (or pass a dict straight
    through, so an image is loaded ONCE and reused by both the input estimate and the request build). Dimensions
    come from the header (content_tokens) — None when unreadable, which the token estimate handles with a flat
    fallback rather than mis-counting the base64 as text (the base64-as-tokens error)."""
    from ... import content_tokens as _ct
    if isinstance(img, dict) and img.get("data_uri"):
        return img
    if isinstance(img, str) and img.startswith("data:"):
        split = _ct._split_data_url(img)
        if not split:
            raise ValueError("images=: unparseable data: URL (need data:<media>;base64,<payload>)")
        media, b64 = split
        dims = _ct.dims_from_b64(b64)
        return {"data_uri": img, "media_type": media or "image/png", "b64": b64,
                "w": dims[0] if dims else None, "h": dims[1] if dims else None}
    import base64 as _b64
    with open(img, "rb") as fh:                          # a missing file raises FileNotFoundError — never a silent skip
        raw = fh.read()
    b64 = _b64.b64encode(raw).decode()
    dims = _ct.dims_from_bytes(raw)
    media = _media_type_of(img, raw)
    return {"data_uri": f"data:{media};base64,{b64}", "media_type": media, "b64": b64,
            "w": dims[0] if dims else None, "h": dims[1] if dims else None}


def _image_input_tokens(images, provider, model, *, missing_dimensions_fallback=False):
    """Count image input tokens using the model's rule; unreadable dimensions are unruled."""
    from ... import content_tokens as _ct
    total = 0
    for info in images:
        if info.get("w") and info.get("h"):
            total += _ct.image_tokens(info["w"], info["h"], provider=provider, model=model)
        elif missing_dimensions_fallback:
            total += _ct.fallback_image_tokens()
        else:
            raise _ct.ImageTokenRuleMissing(f"Image dimensions unavailable for provider={provider!r}, model={model!r}")
    return total


def _image_parts(images, kind):
    """Provider content parts for the loaded images: OpenAI `image_url` parts, Anthropic `image` base64 blocks —
    the two wire formats content_tokens._media_of already reads back, kept in one place so build and count agree."""
    if kind == "anthropic":
        return [{"type": "image", "source": {"type": "base64", "media_type": i["media_type"], "data": i["b64"]}}
                for i in images]
    return [{"type": "image_url", "image_url": {"url": i["data_uri"]}} for i in images]   # openai / compatible


_NOMINAL_OUT_TOKENS = 2000   # output allowance for a call that did not pin max_tokens, for TPM pacing ONLY (input
# dominates TPM for the classification/extraction fans that actually 429; a soft rate bucket needs a ballpark, and
# Step-3 self-calibration from real 429 headers corrects the aggregate). NOT a billing figure and NOT the ceiling.


def _est_call_tokens(prompt, system, out_tokens, model=None, intent=None):
    """Estimated INPUT+OUTPUT tokens for one call — the amount the dispatch TPM bucket debits so a fan can't blow a
    provider's tokens/minute limit (the real 429 axis). INPUT via a cheap chars→tokens heuristic (no tokenizer on the
    hot path — a soft rate bucket wants a ballpark, not a billing count). OUTPUT: the caller's max_tokens when pinned;
    else the LEARNED expected output for this (model, intent) via expected_output.expect — OUTPUT tokens/minute is
    metered on the ACTUAL output produced, so pacing must reflect what the intent really emits, NOT a flat nominal that
    under-counts output-heavy work (the opus run that produced 126K out); else a nominal allowance. Deliberately
    arithmetic (a bound on a real quantity), never a meaning judgement."""
    n_in = (len(prompt) if isinstance(prompt, str) else len(str(prompt or ""))) // 4
    n_sys = (len(system) // 4) if system else 0
    n_out = int(out_tokens) if out_tokens else 0
    if not n_out and model and intent:                   # unpinned → pace on the LEARNED per-intent output, not nominal
        try:
            from ... import expected_output
            n_out = int((expected_output.expect(model, sig=intent) or (0,))[0] or 0)
        except Exception:
            n_out = 0
    return n_in + n_sys + max(0, n_out or _NOMINAL_OUT_TOKENS)


ANTHROPIC_VISION_READ_TIMEOUT_FLOOR_S = 60.0


def _canonical_chat_dispatch_spelling(model):
    """Preserve declared lane spellings while canonicalizing API dispatch ids."""
    from ... import models as send_model_catalog
    from ...store.reference_data import model_catalog as send_spelling_catalog
    record = send_spelling_catalog.model_record(model) or {}
    canonical = send_spelling_catalog.dispatch_model_id(record, send_model_catalog.canonical_model_id(model))
    bare = model.split(":", 1)[-1]
    if canonical == model or any(bare in spellings for spellings in (record.get("lane_spellings") or {}).values()):
        return model
    return model.split(":", 1)[0] + ":" + canonical if ":" in model else canonical


def _call_once(model, prompt, max_tokens=None, system=None, reasoning=None, schema=None, timeout_s=None,
               _skip_lane=False, no_metered_fallback=False, images=None, _no_sub=False, _internal_pin=False,
               temperature=None, top_p=None, seed=None, _recovery_proof=None, intent=None,
               auth_over_quota=False, executor=None, allow_metered_fallback=False, _successor_defer=False,
               _fallback_release_admission=None):
    """One raw request. Everything public goes through `call`, which adds the input and output guards.

    NO DEFAULT CAP. This carried `max_tokens=512` — the last place a number nobody chose could still reach a
    provider. _call_guarded always resolves a real budget before calling here, so a None arriving at this
    function means someone reached the raw path directly and never picked a budget; that is refused rather
    than silently given the smallest cap in the codebase."""
    if _recovery_proof is not None:
        _recovery_proof.assert_metered_recovery()
    if max_tokens is None:
        raise ValueError(
            "_call_once needs an explicit max_tokens. It is the raw path — the measured budget lives in "
            "call()/_call_guarded, so use those unless you have deliberately chosen a number. A default "
            "here is how a cap nobody picked ends up truncating a real answer.")
    model = _canonical_chat_dispatch_spelling(model)
    prov = provider_for(model)
    raw = model.split(":", 1)[1] if ":" in model else model
    from .schema import unserved_endpoint_reason
    _endpoint_unserved = unserved_endpoint_reason(raw)
    if _endpoint_unserved:
        if no_metered_fallback:
            _raise_no_metered_fallback_refusal(None, "endpoint unserved", model, False)
        return {"provider": prov, "model": raw, "text": None, "in_tok": 0, "out_tok": 0,
                "latency": 0.0, "cost": None, "finish_reason": None,
                "preflight_unmet": True, "error": _endpoint_unserved}
    if prov not in PROVIDERS:
        # An unknown/unregistered provider — e.g. a caller passed 'google:…' when the registered id is 'gemini'/'agy'.
        # A bare PROVIDERS[prov] KeyError here used to surface as transport_error and get RETRIED; it is a DETERMINISTIC
        # preflight failure (the call can never be made), so return it MARKED → vendor_call._classify → PREFLIGHT_UNMET
        # (non-retryable), naming the registered providers so the CALLER fixes the id instead of the queue retrying a
        # config bug. Honest, not a silent alias (auto-mapping google→gemini would hide the mistake).
        return {"provider": prov, "model": raw, "text": None, "in_tok": 0, "out_tok": 0, "latency": 0.0,
                "cost": None, "finish_reason": None, "preflight_unmet": True,
                "error": "unknown provider %r — not registered. Use one of: %s (or register_provider())."
                         % (prov, ", ".join(sorted(PROVIDERS)))}
    spec = PROVIDERS[prov]
    # `finish_reason` is carried so callers can tell a COMPLETE answer from a TRUNCATED one.
    # Without it a caller inspecting r["text"] cannot distinguish "the model said this" from
    # "the model was cut off mid-sentence", and a truncated body that parses to nothing reads
    # as a member with no findings. It is a declared field on every provider's response, so
    # surfacing it is parsing, not inference.
    base = {"provider": prov, "model": raw, "text": None, "in_tok": 0, "out_tok": 0, "latency": 0.0, "cost": None, "finish_reason": None}
    # MEASUREMENT DETERMINISM KNOBS — caller-supplied, STANDARDIZED across providers through the ONE capability SSOT
    # (generation_support): the requested knobs are split into what THIS provider/model honors (applied to the metered
    # request below, identically in both the openai-compat and anthropic branches) and what it cannot (dropped). The
    # lane path never reaches here with them set — call() forced the metered API when any was given. Stamped on `base`
    # so EVERY return carries, consistently for every vendor, what was REQUESTED, what was APPLIED, and what was
    # DROPPED — a replicate is distinguishable from an effort/knob change, and a dropped knob is never silent.
    _gen_params = {k: v for k, v in (("temperature", temperature), ("top_p", top_p), ("seed", seed)) if v is not None}
    _gen_applied = {}
    if _gen_params:
        _support, _support_unavailable_reason = generation_support_details(prov, raw)
        _gen_applied = {k: v for k, v in _gen_params.items() if k in _support}
        _gen_dropped = {k: v for k, v in _gen_params.items() if k not in _support}
        base = {**base, "gen_params": _gen_params, "gen_params_applied": _gen_applied or None,
                "gen_params_dropped": _gen_dropped or None}
        if _gen_dropped and _support_unavailable_reason:
            base["gen_params_dropped_reason"] = _support_unavailable_reason
        if _gen_dropped:
            config.warn_once(
                "[spendguard] %s/%s does not honor %s on a measurement call — applied %s, DROPPED %s (recorded on the "
                "result as gen_params_dropped, never silently lost). seed is OpenAI-only; a reasoning model rejects a "
                "non-default temperature/top_p." % (prov, raw, sorted(_gen_dropped),
                                                    sorted(_gen_applied) or "none", sorted(_gen_dropped)))
    # SUBSCRIPTION LANES (advisor.executor = claude-code | codex | pool): spendguard's own meta prompts
    # ride the matching flat-fee plan — $0 on the billed axis (recorded kind='subscription'); plan VALUE
    # is counted by the matching est-value pipeline (claude-code / codex session logs). Needs NO API key.
    # Any lane failure cools that lane and falls back to the caged API path below — degrade, never break.
    # VISION rides the metered API, never a subscription lane — the lane executors are text-only print-mode CLIs
    # (agy/codex/claude-code) with no image channel, so an images= call skips the lane by construction.
    _configured_lane, _configured_module = _LANES.get(prov, (None, None))
    _lane_refusal_reason = None
    _eff_executor = executor.strip().lower() if executor is not None else _executor()
    _lane = None if (_skip_lane or images) else (
        _lane_for(prov, _eff_executor) if executor is not None else _lane_for(prov)
    )
    # A configured lane can recover even after its shared cooldown.
    if _lane is None and not (_skip_lane or images):
        # A cooldown is a retry schedule, not permission to bill. The recovery ladder owns the
        # final paid transition even when a previous caller cooled the shared lane.
        if _configured_lane and _eff_executor in ("pool", _configured_lane):
            import importlib
            _lane = (_configured_lane, importlib.import_module(f".{_configured_module}", __package__))
    if _lane is None:
        if _skip_lane:
            _lane_refusal_reason = "miss"
        elif images:
            _lane_refusal_reason = "not-eligible: image calls are not supported by subscription lanes"
        elif _configured_lane is None:
            _lane_refusal_reason = "not-eligible: provider has no configured subscription lane"
        elif _eff_executor not in ("pool", _configured_lane):
            _lane_refusal_reason = f"ambient-api: executor={_eff_executor} does not enable {_configured_lane}"
        else:
            _lane_refusal_reason = "not-eligible"
    if _lane and (_lane_too_big(_lane[0], prompt) or (
            allow_metered_fallback and not no_metered_fallback       # the caller chose this vendor's API as the way out
            and not lane_carries_prompt(_lane[0], prompt, system, model=raw))):
        _lane_refusal_reason = "too-big"
        _lane = None
    elif _lane and _exact_lane_gate_reason(enabled=True, marked_unserved=False,
                                          model_cooling=_lane_model_cooling(_lane[0], raw)) == "cooling":
        _lane_refusal_reason = "cooling"
        _lane = None                                 # prompt too big for this lane, OR this MODEL was rejected here
        #                                              recently (the API served it) → straight to API, don't re-intercept
    if _lane is None and prov == "gemini":           # METERED namespace: effort is a PARAMETER, not an id suffix.
        _bare, _tier = metered_fallback_id(prov, raw)  # the catalog also maps a lane base to a different API id.
        if _bare != raw or _tier:
            raw, base["model"], reasoning = _bare, _bare, (reasoning or _tier)
    if _lane:
        _shared_lane_quota_cost = _adapter_lane_quota_cost()
        lane_name, lane_mod = _lane
        _shared_lane_quota_cost.apply_anthropic_avoidance([lane_name], auth_over_quota=auth_over_quota)
        _token_cost = _shared_lane_quota_cost.measured_lane_token_cost(intent).get(lane_name) or {}
        _projected_tokens = _token_cost.get("tokens_per_call")
        if _projected_tokens is not None:
            _shared_lane_quota_cost.enforce_single_call_plan_fraction(
                lane_name, _projected_tokens, auth_over_quota=auth_over_quota, token_costs={lane_name: _token_cost})
        # THE SHAPE MUST RIDE THE PROMPT ON A LANE, AND THE DEADLINE MUST BE THE CALLER'S. A CLI completion
        # takes no response_format / forced-tool parameter, so a caller's `schema` was silently dropped here —
        # the model returned prose, output_contract rejected it, and the lane looked "unreliable" when it was
        # simply never told what to emit. Fold the shape into the system prompt (the same channel the
        # OpenAI-compatible path uses at line ~299) and let output_contract validate the text. And hand the
        # lane the caller's timeout_s, not its own 300s default, so a lane call is bounded exactly like the API
        # call it stands in for (a hung CLI must not outlive the budget the panel enforces on every vendor).
        _lane_sys = system
        if schema is not None:
            _shape = json_schema_request("compat", schema).get("_schema_prompt")
            if _shape:
                _lane_sys = ((system + "\n\n") if system else "") + _shape
        # Floor the lane deadline so a slow CLI/plan call is not timed out by a metered call's tight budget and
        # churned to the paid API. The upper limit is _lane_deadline_limit: the declared per-route ceiling for a
        # timeout the caller stated, the executor's own default for a call that stated none. The floor is
        # PER-LANE (lane_mod.MIN_TIMEOUT_S, else the global): a codex COLD start needs ~75s+ (keep the generous
        # global floor), but a lane whose real latency is a few seconds (agy ~5s) declares a SHORT floor so a FLAKY
        # lane fails fast and degrades to the metered API in seconds, not 150s — the user gets a timely answer, and
        # the miss then cools the lane so subsequent calls skip it. The lane is $0, so the wait costs latency, not money.
        _deadline_state = _applied_deadline_context.get()
        _lane_limit, _lane_limit_basis = _lane_deadline_limit(lane_name, lane_mod, timeout_s, _deadline_state)
        _lane_floor = int(getattr(lane_mod, "MIN_TIMEOUT_S", LANE_MIN_TIMEOUT_S))
        if timeout_s is not None:
            _lane_timeout, _lane_budget_basis = min(_lane_limit, float(timeout_s)), "caller"
        else:
            from . import vendor_call as _lane_budget_vendor
            _sized_timeout, _lane_budget_basis = _lane_budget_vendor.time_budget(
                prov, raw, sig=_lane_budget_vendor.class_sig(raw, intent),
                in_chars=len(prompt or "") + len(system or ""))
            _lane_timeout = min(_lane_limit, max(_lane_floor, _sized_timeout or _lane_floor))
        _lane_deadline = time.monotonic() + _lane_timeout
        if _deadline_state is not None and not _deadline_state["lane_selected"]:
            if timeout_s is not None:
                _public_basis = _lane_limit_basis if float(timeout_s) > _lane_limit else "caller_timeout"
            elif (_sized_timeout or _lane_floor) > _lane_limit:
                _public_basis = _lane_limit_basis
            elif not _sized_timeout or _sized_timeout < _lane_floor or _lane_budget_basis == "lane-floor":
                _public_basis = "lane_floor"
            elif _lane_budget_basis == "reasoning-floor":
                _public_basis = "reasoning_floor"
            else:
                _public_basis = "measured_latency"
            if _public_basis != "caller_timeout" or _deadline_state["seconds"] is None:
                _deadline_state.update(seconds=_lane_timeout,
                                       deadline_at=_deadline_state["started_at"] + _lane_timeout,
                                       basis=_public_basis)
            _deadline_state["ceiling_s"] = _lane_limit if _public_basis == _lane_limit_basis else None
            _lane_deadline = min(_lane_deadline, _deadline_state["deadline_at"])
            _deadline_state["lane_selected"] = True
        if _lane_timeout <= 0:
            refusal = _admission_refusal_errors.LaneRetryableRefusal(
                "lane caller deadline exhausted during admission")
            refusal.reason, refusal.lane, refusal.retry_after = "miss:deadline_expired", lane_name, 0.0
            raise refusal
        # AGY namespace: effort rides the MODEL-ID SUFFIX, and agy ignores the reasoning kwarg. So a bare id +
        # reasoning=medium must be respelled gemini-…-flash-medium here, or the tier is silently dropped and the lane
        # runs its default. Non-gemini lanes take the id unchanged.
        _listing = _reference_data_accessors.resolve_lane_listing_model_ids("gemini") if prov == "gemini" else None
        _listing_unverified = prov == "gemini" and not _listing
        _lane_model = _compose_gemini_reasoning(raw, reasoning, listing=_listing) if prov == "gemini" else raw

        _json_reasks_used = 0
        _recovery_errors = {}
        _rate_attempts = 0

        def _retain_recovery_error(error):
            if error:
                _recovery_errors.setdefault((type(error), str(error)), error)

        def _record_lane_attempt_failure(result, elapsed, concurrency, corrected_sys):
            nonlocal _rate_attempts
            from spendguard.store.call_corpus import call_corpus_accessors as _failure_corpus
            from ... import lane_recovery as _failure_recovery
            result = {**result, "elapsed_s": elapsed, "budget_s": _lane_timeout}
            if _failure_recovery.provider_refusal_kind(result) in {"load_testable_rate_limit", "too_fast", "overloaded"}:
                from ... import dispatch as _lane_dispatch
                _rate_attempts += 1
                _key = f"lane:{lane_name}"
                _lane_dispatch.shrink_connection_window(_key, result)
                _delay = _failure_recovery.lane_retry_delay(result, _rate_attempts)
                result = {**result, "_rate_limit_delay_s": _delay, "_lane_window_recorded": True}
            if _failure_recovery.provider_refusal_kind(result) == "allowance":
                from spendguard.manage.token_operations import dispatch as _lane_dispatch
                _lane_dispatch.hold_plan_until_reset(lane_name, result)
            if _failure_recovery.classify_lane_failure(result) == "unknown":
                auth_status = _authoritative_lane_auth_status(lane_name)
                if isinstance(auth_status, dict):
                    result = {**result, "auth_status": auth_status,
                              "auth_confirmed": auth_status.get("authed") is False}
            failure = {"result": result, "elapsed_s": elapsed, "budget_s": _lane_timeout,
                       "budget_basis": _lane_budget_basis,
                       "listing_unverified": _listing_unverified,
                       "prompt_chars": len(prompt or "") + len(corrected_sys or ""),
                       "concurrency": concurrency, "concurrency_scope": "process"}
            _failure_corpus.resolve_calls_record_call(
                prov, raw, "subscription", 0.0, latency=elapsed, executor=lane_name,
                intent=intent, outcome="lane_failure", disposition="failed",
                disposition_reason=_failure_recovery.classify_lane_failure(result),
                http_status=result.get("status_code"),
                retry_after=result.get("retry_after_s"),
                in_tok=result.get("in_tok", 0), out_tok=result.get("out_tok", 0),
                in_tok_basis=result.get("in_tok_basis"), prompt_consumption=result.get("prompt_consumption"),
                provider_error=json.dumps(failure, ensure_ascii=True, default=str))
            if result.get("in_tok") is not None and result.get("out_tok") is not None:
                notice = "The provider reported usage; this failed attempt was recorded once and was not retried."
                result = {**result, "_usage_recorded": True, "usage_notice": notice,
                          "error": str(result.get("error") or "") + "; " + notice}
            return {**result, "_lane_failure_recorded": True}

        def _call_lane(_rejected_attempt=None):
            nonlocal _json_reasks_used
            if _listing_unverified:
                _reference_data_accessors.resolve_request_lane_listing_refresh()
            while True:
                _attempt_started = time.monotonic()
                if _attempt_started >= _lane_deadline:
                    refusal = _admission_refusal_errors.LaneRetryableRefusal(
                        "lane caller deadline exhausted before provider attempt")
                    refusal.reason, refusal.lane, refusal.retry_after = "miss:deadline_expired", lane_name, 0.0
                    raise refusal
                with _lane_attempt_inflight(lane_name) as _inflight_count:
                    _attempt_admitted = False
                    try:
                        _corrected_sys = _lane_sys
                        if _json_reasks_used:
                            _corrected_sys = (_lane_sys or "") + "\n\nReturn ONLY a single valid JSON value matching the schema; no prose, no code fence."
                        _lane_request = lane_mod.run_prompt
                        _managed_retry = ({"adapter_managed_retry": True} if
                                          getattr(lane_mod, "ZAI_SUPPORTS_ADAPTER_MANAGED_RETRY", False) else {})
                        if getattr(lane_mod, "LANE_SUPPORTS_FAILURE_CALLBACK", False):
                            _managed_retry["failure_callback"] = lambda failure, started=_attempt_started, corrected=_corrected_sys: _record_lane_attempt_failure(
                                failure, time.monotonic() - started, _inflight_count(), corrected)
                        if schema is not None and getattr(lane_mod, "LANE_SUPPORTS_SCHEMA_OPTION", False):
                            _managed_retry["schema"] = schema
                        from . import execution_accessors as _retry_accessors
                        _retry_token = _retry_accessors.provider_retry_evidence.set(
                            _retry_accessors.ProviderExecutionEvidence.RATE_LIMIT_REJECTED
                            if lane_recovery.lane_rate_limit_rejection_is_retryable(_rejected_attempt or {}) else None)
                        _admitted_token = _retry_accessors.provider_attempt_admitted.set(False)
                        _attempt_retry_after = (_rejected_attempt or {}).get("retry_after_s")
                        _rejected_attempt = None
                        try:
                            _remaining_attempt = _lane_deadline - time.monotonic()
                            if _remaining_attempt <= 0:
                                refusal = _admission_refusal_errors.LaneRetryableRefusal(
                                    "lane caller deadline exhausted before provider attempt")
                                refusal.reason, refusal.lane, refusal.retry_after = (
                                    "miss:deadline_expired", lane_name, _attempt_retry_after)
                                raise refusal
                            with _record_deadline_attempt("lane", lane_name, _remaining_attempt):
                                _s = _lane_request(prompt, system=_corrected_sys, model=_lane_model,
                                                   timeout=_remaining_attempt,
                                                   reasoning=reasoning, max_tokens=max_tokens, **_managed_retry)
                        finally:
                            _attempt_admitted = _retry_accessors.provider_attempt_admitted.get()
                            _retry_accessors.provider_attempt_admitted.reset(_admitted_token)
                            _retry_accessors.provider_retry_evidence.reset(_retry_token)
                        #                                                                        so the escalation ladder can RAISE its cap
                    except Exception as _le:                   # a lane MUST return an {error} dict, never raise — but a lane
                        import spendguard.manage.admission.admission_accessors as _glane
                        if _glane.resolve_is_deliberate_stop(_le):     # a DELIBERATE stop (deadline / refusal / containment) HALTS —
                            raise                              # never swallowed into an error dict and then retried below
                        _s = {"error": f"{lane_name} lane raised {type(_le).__name__}: {_le}",
                              "deadline_expired": isinstance(_le, TimeoutError),
                              "transport_error": isinstance(_le, ConnectionError)}
                    _attempt_concurrency = _inflight_count()
                if not isinstance(_s, dict):               # a non-dict is also a broken contract → treat it as an error
                    _s = {"error": f"{lane_name} lane returned {type(_s).__name__}, not a result dict"}
                _s = check_lane_consumed_whole_prompt(_s, lane_name, prov, _corrected_sys, prompt)
                _reask_shape = False
                if not _s.get("error") and schema is not None:
                    from ... import output_contract as _recovery_contract
                    if not _recovery_contract.check_item((_s.get("text") or "").strip(), schema)[0]:
                        _reask_shape = (not _adapter_provider_already_admitted()
                                        and _json_reasks_used < lane_recovery.recovery_setting("lane_json_reask", 1))
                        _s = {**_s, "error": "lane output did not satisfy requested shape", "shape_miss": True}
                _work_evidence = (any(_s.get(key) is not None for key in ("usage", "in_tok", "out_tok"))
                                  or _s.get("partial_body") or _s.get("completion_bytes") or _s.get("text"))
                if ((_adapter_provider_already_admitted() or _attempt_admitted or
                     (str(_s.get("status_code")) == "429" and _work_evidence))
                        and not lane_recovery.lane_rate_limit_rejection_is_retryable(_s)
                        and (_s.get("error") or not (_s.get("text") or "").strip())):
                    _s = {**_s, "error": _s.get("error") or "provider returned no usable text",
                          "reason": _s.get("reason") or "provider_failed_after_admission",
                          "_admitted_no_retry": True}
                _retain_recovery_error(_s.get("error"))
                if _s.get("error") or not (_s.get("text") or "").strip():
                    _s = _record_lane_attempt_failure(_s, time.monotonic() - _attempt_started,
                                                      _attempt_concurrency, _corrected_sys)
                if _reask_shape:
                    _json_reasks_used += 1
                    _recovery.recovery_event("json_reask", attempt=_json_reasks_used)
                    continue
                return _s
        try:                                          # count once per logical lane call, never on the transient retry
            import spendguard.manage.admission.admission_accessors as bulkgate
            from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
            intent = intent or ((_call_corpus_accessors.resolve_calls_current() or {}).get("intent") or "")
            if not intent.startswith("spendguard:"):
                bulkgate.resolve_check_realtime(bulkgate.resolve_sig(raw or "", template_id=intent or None), raw or "", never_block=True)
        except Exception:
            pass                                      # fail-open — a burst nudge must never break a legit lane call
        from ... import lane_recovery
        _recovery = lane_recovery.LaneRecoveryProof(lane_name)
        def _wait_lane_recovery(delay, deadline, sleep=None):
            from ... import dispatch as _lane_dispatch
            sleep = sleep or time.sleep
            def refuse():
                refusal = _admission_refusal_errors.LaneRetryableRefusal(
                    "lane rate-limit retry requires admission and time within the caller deadline")
                refusal.reason, refusal.lane, refusal.retry_after = "miss:rate_limited", lane_name, delay
                raise refusal
            if deadline is not None and time.monotonic() + delay > deadline:
                return False
            if not _lane_dispatch.holding():
                sleep(delay)
                return True
            suspended = _lane_dispatch.suspend_current_admission()
            sleep(delay)
            remaining = deadline - time.monotonic() if deadline is not None else None
            if not _lane_dispatch.reacquire_suspended_admission(suspended, remaining):
                refuse()
            return True
        def _retry_lane_rejection(result, delay, deadline):
            from ... import dispatch as _lane_dispatch
            if not _lane_dispatch.holding():
                refusal = _admission_refusal_errors.LaneRetryableRefusal(
                    "lane rate-limit retry requires dispatch admission")
                refusal.reason, refusal.lane, refusal.retry_after = "miss:rate_limited", lane_name, delay
                raise refusal
            return _wait_lane_recovery(delay, deadline)
        _carrying_refusal = refuse_uncarriable_lane_prompt(lane_name, prompt, _lane_sys, model=_lane_model)
        from . import vendor_call as _lane_successor_vendor
        _queue_budget_s = lane_recovery.recovery_setting(
            "queue_deadline_s", lane_recovery.QUEUE_HOLD_DEADLINE_DEFAULT_S)
        _paid_permitted = allow_metered_fallback and not no_metered_fallback
        _metered_budget_s = 0.0
        if _paid_permitted and timeout_s is None:
            _metered_budget_s, _metered_basis = _lane_successor_vendor.time_budget(
                prov, raw, sig=_lane_successor_vendor.class_sig(raw, intent),
                default_s=_lane_successor_vendor.DEADLINE_FLOOR_S,
                in_chars=len(prompt or "") + len(system or ""), include_lane_floor=False)
            if (_metered_budget_s >= _lane_timeout
                    and _metered_basis in ("caller", "reasoning-floor")):
                # This route's configured maximum consumes the whole call deadline; the
                # remaining caller deadline itself must bound any eventual paid attempt.
                _metered_budget_s = 0.0
        # The caller's explicit timeout bounds the paid call directly. A queue row has its own
        # storage deadline, so its optional polling interval is not reserved from retry time.
        _retry_deadline = _lane_deadline - _metered_budget_s
        if _carrying_refusal:                          # refused here: nothing started, only permitted routes follow
            s = _record_lane_attempt_failure(_carrying_refusal, 0.0, 0, _lane_sys)
        else:
            s = lane_recovery.retry_free_lane(_call_lane, _recovery, deadline=_retry_deadline,
                                              retry_rejection=_retry_lane_rejection,
                                              invoke_rejected_retry=_call_lane, wait_for_retry=_wait_lane_recovery)
        if _successor_defer and _lane_successor_vendor.is_model_not_found_result(s):
            return {**base, **s, "executor": lane_name, "lane_recovery": _recovery.events}
        if s.get("_admitted_no_retry"):
            return {**base, **s, "executor": lane_name, "lane_recovery": _recovery.events}
        _uncarriable = s.get("reason") == lane_recovery.LANE_PROMPT_OVER_CARRYING_LIMIT
        if _uncarriable and allow_metered_fallback and not no_metered_fallback:
            _recovery.confirm_uncarriable_lane_refusal(s)
            _lane_reason = s["reason"]
            _ra = None
            _auth_causes = []
            _decision_lane_error = s.get("error")
            _failed_free_lanes = [lane_name]
            _shed_free_recovery = lambda: None
        elif s.get("reason") in ("dispatch_saturated", lane_recovery.LANE_RECOVERY_AMBIGUOUS_ADMISSION,
                                 lane_recovery.LANE_PROMPT_OVER_CARRYING_LIMIT):
            return {**base, **s, "text": None, "error": s.get("error"), "reason": s["reason"],
                    "executor": lane_name, "lane_recovery": _recovery.events}
        if not _uncarriable:
            # A "$0 plan reply" is only a real answer if it has CONTENT and — when a shape was requested — SATISFIES it.
            # WHITESPACE-only counts as empty; a non-empty reply that fails the requested schema is a lane MISS, not a
            # success. Either way, name it an error so the call FALLS BACK to the metered API instead of handing the
            # caller a blank/off-shape chunk. (This is the gap behind "the chunks that worked were the ones on the API":
            # an empty/whitespace/off-shape lane reply was recorded as a $0 success and returned, never failing over.)
            _txt = (s.get("text") or "").strip()
            _shape_ok = True
            if _txt and schema is not None:
                try:
                    from ... import output_contract
                    _shape_ok = bool(output_contract.check_item(_txt, schema)[0])   # same validator the caller uses
                except Exception:
                    _shape_ok = True                       # a validator that ITSELF errors is not the lane's fault → keep
            if not s.get("error") and _txt and _shape_ok:  # SUCCESS: no error, real content, AND (if asked) the shape
                _lane_note_ok(lane_name, prompt)         # proven-good watermark: this lane answered a prompt this big
                if lane_name not in _lane_echoed:        # operator-only (opt-in): which $0 plan served — once per lane per run
                    _lane_echoed.add(lane_name)
                    _lane_chatter(f"[spendguard] 🛣  {lane_name} plan is serving {raw} prompts this run ($0 billed, not the metered API)")
                # RECORD THE APPLIED EFFORT, NOT THE REQUESTED TIER. A lane CLI may map the request to its own scale
                # (codex 'minimal'→'none'); recording the request would mislabel what RAN and make a lane call look like
                # it under- or over-reasoned vs its metered twin when it did not. The executor reports the effort it
                # actually applied (`s['effort']`); fall back to the requested tier only for a lane that reports none.
                _applied_eff = s.get("effort") if s.get("effort") is not None else reasoning
                from ... import vendor_call as _vc
                from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
                _call_corpus_accessors.resolve_calls_record_call(prov, raw, "subscription", 0.0,
                             in_tok=s.get("in_tok", 0), out_tok=s.get("out_tok"), latency=s.get("latency"),
                             finish=s.get("finish_reason"),
                             executor=lane_name, effort=_applied_eff,
                             outcome=_vc.OK, disposition="served",
                             disposition_reason="listing_unverified" if _listing_unverified else None,
                             in_tok_basis=s.get("in_tok_basis"), prompt_consumption=s.get("prompt_consumption"))
                _recovery.recovery_event("served", executor=lane_name)
                return {**base, "lane_recovery": _recovery.events, "text": s["text"], "in_tok": s.get("in_tok", 0), "out_tok": s.get("out_tok", 0),
                        "latency": s.get("latency", 0.0), "cost": 0.0, "executor": lane_name,
                        "effort": _applied_eff, "finish_reason": s.get("finish_reason"), "error": None,
                        "output_limit_sent": s.get("output_limit_sent"), "in_tok_basis": s.get("in_tok_basis"), "prompt_consumption": s.get("prompt_consumption"),
                        "prompt_messages": s.get("prompt_messages", 1),
                        "vendor_turns": s.get("vendor_turns"),
                        "listing_unverified": _listing_unverified}
            # STRUCTURED miss reason — a CODE, not the free-form error string — so a consumer splits shed vs shape vs
            # empty vs quota without parsing prose (the lane twin of the vision runner's reason codes). The branch below
            # ALREADY knows the category; this only names it.
            if not s.get("error"):                         # no error but not a usable answer → say WHY (empty vs off-shape)
                _lane_reason = "empty" if not _txt else "shape_miss"
                s = {**s, "error": (f"{lane_name} lane returned no usable text (empty/whitespace)" if not _txt
                                    else f"{lane_name} lane output did not satisfy the requested shape → API")}
            elif s.get("shape_miss"):
                _lane_reason = "shape_miss"
            else:
                _lane_reason = lane_recovery.classify_lane_failure(s)
            _ra = s.get("retry_after_s") if isinstance(s, dict) else None
            if _ra is None and _lane_reason in {"rate_limited", "transient"}:
                _ra = lane_recovery.recovery_setting("backoff_s", 1.2)
            if _ra is not None:
                # A STRUCTURED quota/exhaustion signal the lane EXECUTOR parsed from its own CLI's envelope (a known
                # shape it owns — see antigravity_exec._reset_window_s). This is the one failure the API-outcome
                # doctrine below cannot see: a quota-limited lane's metered API twin answers fine, so the fallback would
                # otherwise read the miss as a SIZE limit and pin a ceiling. Demote it until its reset window — but
                # CAPPED (_max_quota_cool_s), because an oscillating quota (agy) must be re-tested, not bypassed for
                # days. `transient` then tells _learn_from_fallback this was quota, so it learns NO size ceiling.
                _lane_cool(lane_name, seconds=min(float(_ra), _max_quota_cool_s()), reason="quota")
            # POSITIVE AUTH CHECK — ask the lane's OWN status command whether it is logged in (a STRUCTURAL loggedIn bool /
            # exit code, never a parse of error prose). A CONFIRMED logout is upgraded to reason 'auth': it ALWAYS surfaces
            # + records a persistent alert (even when the metered fallback below SUCCEEDS — a logged-out $0 lane silently
            # bills the API, the exact gap the user hit), and it fails over like a lane_error even under --refuse-billed (a
            # DOWN lane is not a task the caller opted out of). A lane with no cheap status command answers None → behavior
            # unchanged. Skipped for a quota miss (a known transient, not a logout). Cached, $0 for a lane already checked.
            _auth_causes = []
            if _lane_reason not in {"rate_limited", "transient"}:
                _astat = s.get("auth_status") or _authoritative_lane_auth_status(lane_name)
                if isinstance(_astat, dict):
                    _auth_causes = list(_astat.get("causes") or [])
                    if _auth_causes:
                        _recovery.recovery_event("auth_observation", causes=_auth_causes)
                if _surface_confirmed_lane_logout(lane_name, _astat):
                    _lane_reason = "auth"
                    _recovery.classification = "permanent"
                    _recovery.recovery_event("classified", classification="permanent", evidence=_astat)
            if _lane_reason == "deadline_expired":
                _retain_recovery_error(f"elapsed {s.get('elapsed_s')} s of caller budget {s.get('budget_s')} s")
            _retain_recovery_error(s.get("error"))
            if no_metered_fallback and getattr(_sub_guard, "on", False):
                # EXPLICIT $0-ONLY caller (--refuse-billed): EVERY lane miss stays a free error, including an executor/auth
                # outage. This is deliberately the rare exception to ensure-success; without this opt-in, the ladder below
                # exhausts quality-proven free lanes and then uses the metered twin. The structured reason is preserved so
                # a caller can distinguish task-unsuitable from infrastructure-down without parsing prose.
                _raise_no_metered_fallback_refusal(lane_name, f"miss:{_lane_reason}", model,
                                                   intent=intent,
                                                   attempt_recorded=True, retry_after=_ra,
                                                   lane_error="; ".join(str(error) for error in _recovery_errors.values()),
                                                   **({"causes": _auth_causes} if _auth_causes else {}))
            if _lane_reason == "unknown" and not no_metered_fallback:
                _surface_lane_down(lane_name, s.get("error"))  # empty); the ladder below reroutes + cools via _learn_from_fallback
            # LANE FAILED. REACTIVE FAILOVER FIRST: before paying the metered API, exhaust every $0 arm whose measured
            # bandit quality holds for this intent, best measured headroom first. Each substitute is itself free-only, so a
            # miss can never silently meter early; only after the quality-equivalent free set is exhausted do we use the
            # original model's metered twin. Routed through call() so each arm resolves its own budget and lane.
            # `_no_sub` (caller's no_substitution=True) pins the vendor: the requested model answers or errors, never a
            # silent swap — for calls where the vendor IS the measurement (a cross-vendor panel / adjudication).
            _failed_free_lanes = [lane_name]

            _recovery.shed_checked = True
            _recovery.recovery_event("shed", pinned=bool(_no_sub))
            def _shed_free_recovery():
                if _no_sub or getattr(_sub_guard, "on", False):
                    return None
                try:
                    from ... import lane_balance
                    import spendguard.manage.admission.admission_accessors as _recovery_admission
                    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
                    _intent = (_call_corpus_accessors.resolve_calls_current() or {}).get("intent")
                    _free_subs = lane_balance.quality_equivalent_free_substitutes(
                        _intent, model, excluded=[lane_name], prompt=prompt, system=system)
                    _free_subs = [candidate for candidate in _free_subs
                                  if _recovery_admission.resolve__ready(_LANES.get(provider_for(candidate), (None,))[0])]
                    if not _free_subs and _intent:
                        _ready_alt = _recovery_admission.resolve__best_ready_alt_lane(lane_name, prompt=prompt, system=system)
                        if _ready_alt:
                            _free_subs = [_ready_alt[1]]
                except Exception as _quality_error:
                    import spendguard.manage.admission.admission_accessors as _quality_gate
                    if _quality_gate.resolve_is_deliberate_stop(_quality_error):
                        raise
                    _recovery.recovery_event("bug", decision="shed evidence unavailable", error=str(_quality_error))
                    raise lane_recovery.LaneRecoveryViolation("cannot establish free substitute availability") from _quality_error
                for _rsub in _free_subs:
                    _rsub_lane = _LANES.get(provider_for(_rsub), (None,))[0]
                    import spendguard.manage.admission.admission_accessors as _recovery_admission
                    if not _rsub_lane or not _recovery_admission.resolve__ready(_rsub_lane):
                        continue
                    if _fallback_release_admission is not None:
                        _fallback_release_admission.release_primary()
                    _rwhy = "measured quality holds; $0 lane before metered fallback"
                    _lane_chatter(f"[spendguard] lane-balance REACTIVE: {lane_name} lane failed → {_rsub} ({_rwhy})")
                    _sub_guard.on = True
                    try:
                        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
                        with _call_corpus_accessors.resolve_calls_redirect_context(model, "fallback ladder: " + _rwhy, _rsub_lane):
                            _remaining_timeout = _lane_deadline - time.monotonic()
                            if _remaining_timeout <= 0:
                                refusal = _admission_refusal_errors.LaneRetryableRefusal(
                                    "lane caller deadline exhausted before substitute attempt")
                                refusal.reason, refusal.lane, refusal.retry_after = "miss:deadline_expired", lane_name, _ra
                                raise refusal
                            try:
                                _rr = call(_rsub, prompt, max_tokens=max_tokens, system=system, reasoning=reasoning,
                                           schema=schema, timeout_s=_remaining_timeout, no_metered_fallback=True,
                                           _inherit_root_call=True)
                            except Exception as _free_refusal:
                                from spendguard.manage.admission.spend_refusal_error import MeteredCallRefused
                                _shared_lane_quota_cost = _adapter_lane_quota_cost()
                                if isinstance(_free_refusal, _shared_lane_quota_cost.PlanQuotaRefusal):
                                    _ready_substitutes = [candidate for candidate in _free_subs
                                                          if (candidate_lane := _LANES.get(provider_for(candidate), (None,))[0])
                                                          and _recovery_admission.resolve__ready(candidate_lane)]
                                    _refusal = _shared_lane_quota_cost.handle_alternative_plan_share(
                                        error=_free_refusal, lane=_rsub_lane, model=_rsub,
                                        eligible_lanes=len(_ready_substitutes))
                                    _retain_recovery_error(_refusal["error"])
                                    continue
                                if not isinstance(_free_refusal, MeteredCallRefused):
                                    raise
                                for _cause in getattr(_free_refusal, "causes", []):
                                    if _cause not in _auth_causes:
                                        _auth_causes.append(_cause)
                                _rr = {"text": None, "error": getattr(_free_refusal, "lane_error", None) or str(_free_refusal), "cost": None,
                                       "executor": _rsub_lane}
                    finally:
                        _sub_guard.on = False
                    if not _rr.get("error"):
                        _recovery.recovery_event("served", executor=_rsub_lane)
                        _lane_cool(lane_name, reason="failover")   # primary failed → back off; the substitute carried it
                        return {**_rr, "lane_recovery": _recovery.events, "substituted_from": model, "substitution": _rwhy}
                    _retain_recovery_error(_rr.get("error"))
                    if _rsub_lane and _rsub_lane not in _failed_free_lanes:
                        _failed_free_lanes.append(_rsub_lane)
                return None
            _shed_result = _shed_free_recovery()
            if _shed_result is not None:
                return _shed_result

            def _poll_free_recovery():
                _primary_result = _call_lane()
                if not _primary_result.get("error") and (_primary_result.get("text") or "").strip():
                    return _primary_result
                _retain_recovery_error(_primary_result.get("error"))
                _poll_result = _shed_free_recovery() or _primary_result
                return _poll_result
            # Reuse the durable synchronous queue. Re-probe the primary directly so its cooldown cannot
            # turn a recoverable transport failure into a paid skip. No running invocation is cancelled.
            from ... import lane_queue
            from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
            _recovery.recovery_event("queue")
            _hold_intent = (_call_corpus_accessors.resolve_calls_current() or {}).get("intent") or "lane-recovery"
            # This is an inline availability hold, not another full lane-work attempt.  Its own configured
            # deadline keeps the calling path bounded independently of vendor_call.time_budget(), whose lane
            # floor is intentionally large enough for cold-started subscription work.
            _hold_deadline_s = min(_queue_budget_s, max(0.0, _lane_deadline - time.monotonic()
                                                         - _metered_budget_s))
            _hold_deadline_basis = "lane_recovery.queue_deadline_s"
            _held = lane_queue.hold_free_recovery(
                _hold_intent, prompt, _poll_free_recovery,
                deadline_s=_hold_deadline_s,
                deadline_at=_lane_deadline,
                poll_s=lane_recovery.recovery_setting("queue_poll_s", 1.0),
                wait_for_poll=lambda delay, _end, sleep: _wait_lane_recovery(delay, _lane_deadline, sleep))
            _held.setdefault("_free_hold", {})["deadline_basis"] = _hold_deadline_basis
            _hold_outcome = _held.get("_free_hold", {})
            # Queue proof means that the hold ran to an explicit outcome.  Durable disposition is separate
            # work-integrity evidence and must not erase a completed queue rung when terminal persistence is
            # unavailable (nor manufacture queue proof when no hold outcome was returned).
            _recovery.queue_checked = "deadline_exhausted" in _hold_outcome
            _recovery.recovery_event("queue_outcome", **_held.get("_free_hold", {}))
            if (_held.get("status_code") == 400
                    and _held.get("error_code") in _execution_accessors.UNSERVABLE_MODEL_ERROR_CODES):
                from ... import lane_servability as _held_lane_servability
                _held_lane_servability.record_structured_lane_rejection(lane_name, raw, _held)
            if not _held.get("error") and (_held.get("text") or "").strip():
                if _held.get("substituted_from"):
                    return _held
                # Record locally; never mutate the executor shared by concurrent callers.
                _lane_note_ok(lane_name, prompt)
                _recovery.recovery_event("served", executor=lane_name)
                _call_corpus_accessors.resolve_calls_record_call(prov, raw, "subscription", 0.0,
                                            in_tok=_held.get("in_tok", 0), out_tok=_held.get("out_tok"),
                                            executor=lane_name, outcome="ok", disposition="served",
                                            in_tok_basis=_held.get("in_tok_basis"),
                                            prompt_consumption=_held.get("prompt_consumption"))
                return {**base, **_held, "cost": 0.0, "executor": lane_name, "lane_recovery": _recovery.events}
            _initial_lane_error = s.get("error")
            _final_lane_error = _held.get("error")
            _decision_lane_error = _initial_lane_error
            _retain_recovery_error(_final_lane_error)
            if len(_recovery_errors) > 1:
                _final_error_key = (type(_final_lane_error), str(_final_lane_error))
                _decision_lane_error = "; ".join(
                    f"{'initial' if index == 0 else 'final poll' if key == _final_error_key else 'poll'}: {error}"
                    for index, (key, error) in enumerate(_recovery_errors.items())
                )
            _raise_no_metered_fallback_refusal(lane_name, f"miss:{_lane_reason}", model,
                                               _paid_permitted and 0 < _lane_deadline - time.monotonic()
                                               and _lane_deadline - time.monotonic() >= _metered_budget_s,
                                               intent=intent,
                                               attempt_recorded=True, retry_after=_ra,
                                               lane_error=_decision_lane_error,
                                               **({"causes": _auth_causes} if _auth_causes else {}))
        # No substitute (or it also failed) → fall back to the API on the SAME prompt (this recurses with the lane
        # disabled, so the existing API path runs once, unchanged) and let its OUTCOME settle whether the lane was
        # unsuitable for this prompt (keep it) or genuinely down (cool it).
        # ATOMIC-PAIR FIDELITY (the reasoning-equivalence map): the lane just tried its realization of `reasoning`; its
        # SAME-provider metered twin must fall back at EQUAL-OR-GREATER reasoning and on the SERVED equal-model id —
        # never UNDER-reason (an agy/Gemini 'minimal' runs the lane's default tier, so its metered fallback must match,
        # not drop to 'none') and never strand on a stale alias (claude-haiku-4-5 → the served dated id). resolve() is
        # $0 (cached) and wrapped so a map hiccup degrades to the prior behaviour, never breaks the fallback.
        _fb_model, _fb_reasoning = model, reasoning
        try:
            _base_m, _suf_lv = _reference_data_accessors.resolve_parse_use_name(raw, lane_name)
            _cell = _reference_data_accessors.resolve_resolve_metered(
                lane_name, _base_m, reasoning or _suf_lv
            )
            _fb_reasoning = _cell["metered_effort"]                    # EQUAL, proven-lesser, or rounded-up (never less)
            if _cell.get("metered_model"):
                _fb_model = f"{prov}:{_cell['metered_model']}"         # the SERVED equal-model id (resolves stale alias)
        except Exception:
            _fb_model, _fb_reasoning = model, reasoning                # map unavailable → prior behaviour, never break
        _last_ready = _shed_free_recovery()
        if _last_ready is not None:
            return _last_ready
        from ... import reliability as _recovery_health
        if any(r.get("kind") == "metered" and r.get("resource") == prov
               for r in _recovery_health.health_reds()):
            raise _admission_refusal_errors.SpendGateRefused(
                f"free recovery exhausted and same-provider metered resource {prov} is unreachable")
        _gate_model = _fb_model.split(":", 1)[-1]
        _recovery.authorize_metered_recovery(prov, _gate_model, prompt, system, max_tokens)
        _recovery.assert_metered_recovery()
        # ITEM 4 — the metered twin is about to serve BECAUSE this $0 lane went down: stamp the lane it fell FROM on the
        # ledger, so `SUM(cost) WHERE fell_from=lane` is the metered $ spent (the $0 savings lost) while that lane was
        # down. The SUCCESS row is written by gate._record_rt DURING this dispatch (on this thread), so scope it via the
        # thread-local context; ALSO stamp the returned dict so a FAILED fallback (recorded later in the outer call) and
        # any consumer reading the result carry the same fact. A plain fact (the lane name), never a judgement about why.
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
        with _call_corpus_accessors.resolve_calls_fell_from_context(lane_name, reason=_lane_reason), _call_corpus_accessors.resolve_calls_redirect_context(
                model, "lane-unavailable: metered fallback", "api"):
            _remaining_fallback = _lane_deadline - time.monotonic()
            if _remaining_fallback <= 0:
                refusal = _admission_refusal_errors.LaneRetryableRefusal("lane deadline exhausted before metered fallback")
                refusal.reason, refusal.lane, refusal.retry_after = "miss:deadline_expired", lane_name, _ra
                raise refusal
            _fallback_est_tokens = _est_call_tokens(
                prompt, system, max_tokens, model=_fb_model,
                intent=intent or (_call_corpus_accessors.resolve_calls_current() or {}).get("intent"))
            with _metered_fallback_admission(
                    _fallback_release_admission, prov, _fb_model, _remaining_fallback, _fallback_est_tokens):
                out = _call_once(_fb_model, prompt, max_tokens=max_tokens, system=system, reasoning=_fb_reasoning,
                                 schema=schema, timeout_s=_remaining_fallback, _skip_lane=True, _no_sub=_no_sub,
                                 _internal_pin=_internal_pin, _recovery_proof=_recovery)
        out = out if isinstance(out, dict) else {"error": "metered fallback returned no result dict", "cost": None}
        out["fell_from"] = lane_name
        out["fell_reason"] = _lane_reason
        if out.get("error"):
            out["_lane_failure_error"] = _decision_lane_error
            out["_lane_failure_retry_after"] = _ra
            out["_lane_failure_causes"] = _auth_causes
        _recovery.recovery_event("metered_outcome", outcome="failed" if out.get("error") else "served")
        if _no_sub and out.get("error"):
            _recovery.recovery_event("coverage_miss", provider=prov, model=raw, reason=_lane_reason, pinned=True)
        out["lane_recovery"] = _recovery.events
        _fallback_cost = out.get("cost")
        _fallback_cost_text = (f"${float(_fallback_cost):.4f}" if _fallback_cost is not None else "cost unavailable")
        _fallback_notice = (f"fell over to metered {_fallback_cost_text} — lanes "
                            f"{', '.join(_failed_free_lanes)} unavailable")
        print(f"[spendguard] ⚠ {_fallback_notice}", file=sys.stderr)
        out["fallback_notice"] = _fallback_notice
        if _uncarriable:
            return out
        _kind = _learn_from_fallback(lane_name, prompt, bool(out.get("error", False)), model=raw,
                                     transient=bool(_ra) or _recovery.classification == "transient")
        # OPERATOR-only (opt-in) commentary on WHY the lane missed + that the API served — off by default so a CONSUMER
        # never sees a lane on the call path. The call already SUCCEEDED on the metered fallback (`out`, returned below);
        # the operator's durable record is reliability.note_lane_* (via _learn_from_fallback / _lane_cool) + `doctor`.
        if _kind == "transient":                       # quota/rate — cooled until reset (capped), re-tested; NOT size
            _cool = int(min(float(_ra or lane_recovery.recovery_setting("queue_poll_s", 1.0)), _max_quota_cool_s()))
            _lane_chatter(f"[spendguard] {lane_name} lane hit a quota/rate limit — cooled {_cool}s then re-tested (NOT a "
                          f"size limit); the API served this call ({str(s['error'])[:60]})")
        elif _kind == "unsuitable":                    # a genuine size limit ABOVE the lane's proven-good size
            _ceil = resource_state.size_ceiling(resource_state.lane_key(lane_name))
            _lane_chatter(f"[spendguard] {lane_name} lane unsuitable above its proven-good size — prompts >= {_ceil} "
                          f"chars now route to API ({str(s['error'])[:60]})")
        elif _kind == "model-cooled":                  # ambiguous miss (schema/content) — back off THIS model briefly
            _lane_chatter(f"[spendguard] {lane_name} lane missed this prompt ({raw}, within its handled size) — backing "
                          f"off that model briefly; the API answered it ({str(s['error'])[:60]})")
        else:                                          # "down" — API also failed (the FAILURE reaches the caller via `out`)
            _lane_chatter(f"[spendguard] {lane_name} lane unavailable — cooling {int(_pool_cooldown_s())}s; the API "
                          f"fallback also failed ({str(s['error'])[:60]})")
        return out
    if no_metered_fallback or (not _skip_lane and _configured_lane and _eff_executor in ("pool", _configured_lane)):
        _size_details = ({"prompt_chars": len(prompt or ""),
                          "lane_window_chars": resource_state.size_ceiling(resource_state.lane_key(_configured_lane))}
                         if _lane_refusal_reason == "too-big" else {})
        _raise_no_metered_fallback_refusal(
            _configured_lane, _lane_refusal_reason or "not-eligible", model,
            allow_metered_fallback and not no_metered_fallback,
            intent=intent,
            **_size_details,
        )
    key = config.api_key(spec["key_env"])
    if not key:
        return {**base, "error": f"no key ({spec['key_env']})"}
    # LIVE-CATALOG PRE-FLIGHT (grounding): a metered id remembered from a past session may be dead now — Gemini
    # rotates ids, and a dead id today surfaces as a mystery provider 404. This mirrors the input-window pre-flight
    # in vendor_call.call (fail here, naming the two facts, instead of paying for a provider rejection). It reuses
    # the served-list primitive vendor_call.served_check (cache-first, $0, no per-call latency; a would-be
    # rejection is CONFIRMED LIVE via serves() so a stale cache can't false-reject) at THIS single choke point, so
    # every vendor/lane path inherits it (vendor_call.call routes through here too). Only a CONFIRMED-stale id is
            # refused — with the currently-served SAME model named agentically (closest_served → price_identity_judge._same_model_as_ours,
    # a meaning call, never string distance). 'unchecked' (no synced list, or discovery unavailable) proceeds: a
    # can't-check is never a rejection. `raw` is already respelled to the bare metered id for gemini above.
    try:
        from ... import vendor_call as _vc
    except Exception:
        _vc = None                                     # packaging edge — nothing to validate against; skip silently
    if prov == "anthropic":
        raw = _served_dated_id(prov, raw)
        base["model"] = raw
    if _vc is not None:
        try:
            _status = _vc.served_check(prov, raw)
            if _status == "stale":
                _same, _live = _vc.closest_served(prov, raw)
                _hint = (f" — did you mean {_same!r} (the currently-served same model)?" if _same
                         else (f" — {len(_live)} models are currently served; `spendguard sync-catalog` lists them"
                               if _live else ""))
                return {**base, "executor": "api", "error_type": "StaleModelId",
                        "error": f"{prov} does not serve {raw!r} (not in its live /models catalog){_hint}."}
            if _status == "unchecked" and _reference_data_accessors.resolve_note_unknown_once(prov):
                import sys as _syscat
                print(f"[spendguard] served-list not synced for {prov} — cannot verify {raw!r} is live; proceeding. "
                      f"Run `spendguard sync-catalog` to catch stale ids at dispatch.", file=_syscat.stderr)
        except Exception as _ce:
            # The PRE-FLIGHT ITSELF failed (a bug, or a corrupted cache) — fail OPEN so a broken check never blocks a
            # real call, but make it VISIBLE once per provider so it can't silently disable the stale-id protection
            # forever (the swallowed-exception blind spot). NOT a stale verdict: a check we couldn't run is unchecked.
            try:
                if _reference_data_accessors.resolve_note_unknown_once(prov):
                    import sys as _scv
                    print(f"[spendguard] served-list check errored for {prov} ({str(_ce)[:80]}) — proceeding "
                          f"UNVALIDATED; a stale id would not be caught. Fix the catalog cache / `sync-catalog`.",
                          file=_scv.stderr)
            except Exception:
                pass                                   # even the warning path must not break the dispatch
    t0 = None
    _cache_read = _cache_write = 0        # prompt-cache usage (read / write tokens), captured per provider below
    _anthropic_reply_error = None
    _anthropic_schema_violation = False
    _effort_sent = None                   # the reasoning_effort ACTUALLY sent — OpenAI-compat only (set in that branch);
    #                                       Anthropic sets this from output_config.effort when schema selects JSON output.
    _eff_requested = None                  # the reasoning tier the CALLER asked for (for the per-call guardrail-A surface)
    _eff_unhonored = False                 # True when that pin could not be honored (minimal→a still-reasoning floor)
    _anthropic_schema_fallback_reason = None
    try:
        sdk_import_started = time.monotonic()
        if spec["kind"] == "anthropic":
            import anthropic
        else:
            import openai
        base["cold_start_s"] = time.monotonic() - sdk_import_started
        if spec["kind"] == "anthropic":
            anthropic_sdk_base_client = getattr(anthropic, "_base_client", None)
            # A CLIENT-SIDE TIMEOUT IS THE ONLY THING THAT ACTUALLY CANCELS A REQUEST. A caller that merely
            # stops waiting (thread.join(timeout=...)) leaves the request running to completion, and it BILLS:
            # measured, a review that saw 18 results was billed for 146 calls, because every abandoned call
            # finished on its own and the caller never learned it existed. Handing the SDK the same budget the
            # caller is enforcing makes abandonment real.
            # timeout: fast-connect / full-read budget (see _http_timeout). max_retries=0: vendor_call owns the
            # retry loop, and the SDK's default of 2 would silently TRIPLE a down vendor's wall time inside a
            # single attempt — invisible to the caller's deadline, which is how the 3h30m run stayed hidden.
            # Vision uses the SDK transport with the owner-approved read floor.
            # An SDK retry bypasses the task admission CAS and can bill twice.
            anthropic_client_options = {"max_retries": 0}
            if timeout_s:
                read_timeout = timeout_s
                if images:
                    admission = _execution_accessors.bulk_fan_admission_context.get()
                    clock = (admission[2] if admission is not None and
                             (len(admission) == 3 or admission[3]) else None)
                    read_timeout = max(timeout_s, ANTHROPIC_VISION_READ_TIMEOUT_FLOOR_S)
                    if clock is not None:
                        read_timeout = (max(0.0, clock.execution_deadline - time.monotonic())
                                        if clock.execution_deadline is not None else clock.graced_budget(read_timeout))
                anthropic_client_options["timeout"] = _http_timeout(read_timeout, anthropic_sdk_base_client)
            c = anthropic.Anthropic(api_key=key, **anthropic_client_options)
            _uc = ([{"type": "text", "text": prompt}] + _image_parts(images, "anthropic")) if images else prompt
            kw = {"model": raw, "max_tokens": max_tokens, "messages": [{"role": "user", "content": _uc}]}
            # MEASUREMENT DETERMINISM — apply the SAME provider-honored knob set the openai branch applies (decided once
            # by generation_support): for anthropic that is temperature/top_p, with seed already split into dropped
            # above (anthropic has no seed param), so the caller's one standardized surface behaves consistently here.
            for _gk, _gv in _gen_applied.items():
                kw[_gk] = _gv
            if system:
                # CACHE the long, stable system prompt: it bills once (a cache WRITE) then reads at a discount on every
                # repeat — the biggest win for a caller sending an identical *_SYSTEM on each call (honestreview's
                # write-time judges). Only when it clears the cache minimum (a real-quantity token bound → deterministic,
                # not a magic judgement); otherwise a plain string. Fail-open: a cached-shape rejection retries plain
                # at the call site below, so a caching hiccup can never break the call.
                kw["system"] = ([{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
                                if _cacheable_system(system) else system)
            # EXTENDED THINKING (a token BUDGET) from a MEASURED fact — models.thinking_budget, never a guess.
            # It CONFLICTS with a forced-tool schema on anthropic, so it is applied ONLY when schema is None; when
            # both are asked for, thinking is suppressed with a one-time notice (never a silent 400). No fact → no
            # thinking (the honest 'default until measured' behaviour). Fail-open below strips it on any rejection.
            from ... import models as _mdl
            _tb = _mdl.thinking_budget(raw, reasoning, max_tokens) if reasoning else None
            if schema is not None:
                from ...store.reference_data import model_default_effort_fact
                _effort_config = ({"effort": reasoning} if reasoning and model_default_effort_fact(raw) else None)
                _eff_requested = reasoning
                _schema_request = json_schema_request("anthropic", schema, model=raw,
                                                     output_config=_effort_config, route="messages")
                _anthropic_schema_fallback_reason = _schema_request.pop("_schema_fallback_reason", None)
                _schema_prompt = _schema_request.pop("_schema_prompt", None)
                if _schema_prompt:
                    _body = kw["messages"][-1]["content"]
                    if isinstance(_body, list):
                        _body[0]["text"] += "\n" + _schema_prompt
                    else:
                        kw["messages"][-1]["content"] = _body + "\n" + _schema_prompt
                kw.update(_schema_request)
                if _tb and "tool_choice" in _schema_request:
                    config.warn_once("[spendguard] anthropic extended thinking is suppressed under a forced-tool "
                                     "schema (they conflict) — call %r WITHOUT schema to use thinking" % raw)
                elif _tb:
                    kw["thinking"] = {"type": "enabled", "budget_tokens": _tb}
            elif _tb:
                kw["thinking"] = {"type": "enabled", "budget_tokens": _tb}
            _mdl.apply_call_params(raw, kw, dialect="anthropic")
            # STREAM, always. The SDK REFUSES a non-streaming request whose max_tokens implies a run over ten
            # minutes ("Streaming is required for operations that may take longer than 10 minutes"), and the
            # threshold is the SDK's, not ours — guessing it would be a magic number that silently rots when
            # they change it. Streaming has no such bound, returns the identical final message and usage, and
            # measured 20/20 with no latency penalty. So the cap can be sized from measured need, which is the
            # whole point of a termination bound, without the transport vetoing it.
            # WALL-CLOCK BOUND (same rationale as the OpenAI-compat path below): the SDK's httpx timeout is
            # PER-READ, so a slow/long streamed body can outlive timeout_s while each chunk arrives in the window.
            # Run the stream on a daemon worker, join at timeout_s, and on timeout CLOSE the client (tears down the
            # connection → cancels the request, stops billing) and raise _CallDeadline. In-time → the full message,
            # so usage/cost stay EXACT. No timeout_s → the plain stream (unchanged).
            def _anth_msg(_kw):                               # one final message; timeout_s bounds it at wall-clock
                nonlocal timeout_s
                state = _applied_deadline_context.get()
                if state is not None and state["deadline_at"] is not None:
                    timeout_s = state["deadline_at"] - time.monotonic()
                    if timeout_s <= 0:
                        raise _CallDeadline("whole-call deadline exhausted before provider attempt")
                with _record_deadline_attempt("provider", prov, timeout_s):
                    return _anth_msg_attempt(_kw)

            def _anth_msg_attempt(_kw):
                if timeout_s:
                    _abox = {}
                    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
                    _apctx = dict(_call_corpus_accessors.resolve_calls_current() or {})      # CARRY the thread-local intent/chain + caller across the
                    _acaller = _call_corpus_accessors.resolve_calls_caller()                 #   daemon boundary: the gated SDK records this call FROM
                    #   the daemon below, whose context is EMPTY and whose stack is threading.py:run — so without this
                    #   the metered row lands intent=None + caller=threading.py:run (the failure vendor_call._attempt
                    #   documents). caller() is resolved HERE, on the worker's real stack, then set inside the daemon.
                    def _astream():
                        try:
                            _call_corpus_accessors.resolve_calls_set_context(intent=_apctx.get("intent"), chain=_apctx.get("chain"),
                                              who=_apctx.get("who") or _acaller,
                                              call_class=_apctx.get("call_class"),
                                              origin_session=_apctx.get("origin_session"),
                                              requested_model=_apctx.get("requested_model"),
                                              redirect_reason=_apctx.get("redirect_reason"),
                                              resolved_lane=_apctx.get("resolved_lane"),
                                              measurement=_apctx.get("measurement"))
                        except Exception:
                            pass
                        try:
                            with _execution_accessors.admit_prepared_provider_call(
                                    c.messages.stream, paid_provider_request=True, **_kw) as _s:
                                _abox["m"] = _s.get_final_message()
                        except BaseException as _be:          # capture ALL (incl. the close-induced error); caller decides
                            _abox["e"] = _be
                    _astream_context = contextvars.copy_context()
                    _ath = threading.Thread(target=lambda: _astream_context.run(_astream), daemon=True)
                    _ath.start()
                    _ath.join(float(timeout_s))
                    if _ath.is_alive():
                        try:
                            c.close()                        # cancel the in-flight request (best-effort billing stop)
                        except Exception:
                            pass
                        try:
                            import spendguard.manage.admission.admission_accessors as _bg_dc   # #3: cut mid-generation → invisible waste (see OpenAI path)
                            _bg_dc.resolve_note_deadline_cancel(model, timeout_s)
                        except (ImportError, AttributeError):
                            pass                             # note_deadline_cancel itself never raises; guard only the import
                        raise _CallDeadline("deadline_exceeded: no completion within %.0fs (wall-clock)" % float(timeout_s))
                    if "e" in _abox:
                        raise _abox["e"]
                    return _abox["m"]
                with _execution_accessors.admit_prepared_provider_call(
                        c.messages.stream, paid_provider_request=True, **_kw) as s:
                    return s.get_final_message()
            t0 = time.monotonic()
            try:
                m = _anth_msg(kw)
            except _CallDeadline:
                raise                                         # a wall-clock deadline HALTS — never a caching retry
            except Exception as error:
                if _adapter_healing_refused_after_admission(error):
                    raise
                _format = (kw.get("output_config") or {}).get("format")
                if schema is not None and _format and getattr(error, "status_code", None) == 400:
                    from .schema import anthropic_compilation_retry_request, remember_rejected_vendor_format
                    _retry, _anthropic_schema_fallback_reason = anthropic_compilation_retry_request(
                        kw, schema, raw)
                    _retry_token = _execution_accessors.provider_retry_evidence.set(error)
                    try:
                        m = _anth_msg(_retry)
                        remember_rejected_vendor_format("anthropic", raw, "messages")
                    finally:
                        _execution_accessors.provider_retry_evidence.reset(_retry_token)
                    # A second compilation failure is propagated; no silent format removal.
                else:
                # FAIL-OPEN once: strip the two OPTIONAL enrichments a model/endpoint might reject — a cached system
                # BLOCK (→ plain string) and the THINKING budget (→ drop it) — so a caching or thinking hiccup can
                # never break the call. If neither was set, there is nothing to relax → re-raise the real error.
                    _retry, _relaxed = dict(kw), False
                    if isinstance(_retry.get("system"), list):
                        _retry["system"] = system; _relaxed = True
                    if "thinking" in _retry:
                        _retry.pop("thinking"); _relaxed = True
                    if _relaxed:
                        _retry_token = _execution_accessors.provider_retry_evidence.set(error)
                        try:
                            m = _anth_msg(_retry)
                        finally:
                            _execution_accessors.provider_retry_evidence.reset(_retry_token)
                    else:
                        raise
            text, _anthropic_reply_error = anthropic_message_reply(m)
            _effort_sent = (kw.get("output_config") or {}).get("effort")
            # Anthropic reports cache usage SEPARATELY: input_tokens is the FRESH (uncached) input; a cache READ and a
            # cache WRITE are their own counts. Total read-side input = fresh + cache_read (the write is priced apart).
            _cache_read = int(getattr(m.usage, "cache_read_input_tokens", 0) or 0)
            _cache_write = int(getattr(m.usage, "cache_creation_input_tokens", 0) or 0)
            in_tok = int(m.usage.input_tokens) + _cache_read
            out_tok = getattr(m.usage, "output_tokens", None)
            # THE FIELD WAS DECLARED AND NEVER SET. `base` has carried "finish_reason": None since this
            # function was written, and the comment above says callers use it to tell a complete answer from
            # a truncated one — but no provider branch ever assigned it, so it was None on every reply and
            # every caller checking it learned nothing. Anthropic calls it stop_reason.
            _finish = getattr(m, "stop_reason", None)
        else:
            OpenAI = openai.OpenAI
            openai_sdk_base_client = getattr(openai, "_base_client", None)
            # Same fast-connect / no-SDK-retry discipline as the anthropic branch: a blackholed OpenAI-compatible
            # endpoint (z.ai, moonshot) must fail on CONNECT in ~10s, not hold the slot for the whole read budget.
            # An SDK retry bypasses the task admission CAS and can bill twice.
            openai_client_options = {"max_retries": 0}
            if timeout_s:
                openai_client_options["timeout"] = _http_timeout(timeout_s, openai_sdk_base_client)
            c = OpenAI(api_key=key, base_url=spec["base_url"], **openai_client_options)
            _uc = ([{"type": "text", "text": prompt}] + _image_parts(images, "openai")) if images else prompt
            msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": _uc}]
            okw = {"model": raw, "messages": msgs}
            if schema is not None:
                _schema_choice = schema_request_choice(_schema_kind(prov), schema, model=raw)
                sk = dict(_schema_choice["fields"])
                # `_schema_prompt` is OURS, not the provider's — it carries the shape that json_object mode
                # cannot express. Sending it as an API parameter would 400; it belongs in the system message,
                # which is the only channel a compat endpoint has for "which JSON".
                extra = sk.pop("_schema_prompt", None)
                sk.pop("_schema_fallback_reason", None)
                _anthropic_schema_fallback_reason = _schema_choice["reason"]
                if extra:
                    msgs = ([{"role": "system", "content": ((system + "\n\n") if system else "") + extra}]
                            + [m for m in msgs if m.get("role") != "system"])
                okw["messages"] = msgs
                okw.update(sk)
            # REASONING IS BILLED AS OUTPUT, AND IT IS MOST OF THE BILL. Measured over a 4-vendor code review:
            # 91% of the cost was output, and 92-98% of that output was reasoning nobody ever sees —
            # glm-5.2 emitted 11,176 tokens per call to deliver 262 tokens of findings.
            #
            # This used to be gated on `re.match(r"(gpt-5|o[134])", raw)`: a hardcoded list of OpenAI's own
            # model names. So the control reached the models that needed it LEAST and never reached kimi-k3
            # or glm-5.2, which reason the most. Both accept the parameter — measured directly, minimal cut
            # kimi-k3 from 316 output tokens to 92 (3.4x) and glm-5.2 from 898 to 60 (15x).
            #
            # It now goes to EVERY OpenAI-compatible endpoint. Nothing had to be guessed about which models
            # support it, because the retry below already drops the parameter for any endpoint that refuses —
            # the guard was protecting against a case that was already handled, at the cost of the saving.
            # NO DEFAULT. Sending "minimal" to everything was a hand-picked bound wearing a cost saving,
            # and MEASURED it destroys the work: glm-5.2 reviewing calls.py at minimal returned 10 output
            # tokens and ZERO findings, where the same file at high returned 793 tokens and correctly found
            # the naive-local-timestamp bug. The "96x cheaper" that came out of the first measurement was
            # 96x cheaper because it had stopped reviewing.
            #
            # It is not even monotonic: kimi-k3 found MORE at minimal on pricing.py (3) than at high (2).
            # Effort is a property of (call-class, model) and only measurement can settle it — the same rule
            # already applied to max_tokens and to the deadline, and the only one of the three still being
            # set by hand.
            #
            # Until a class has a measured effort, send NOTHING and let the vendor use its own default. An
            # invented bound is worse than no bound: no bound is at least honest about being unmeasured.
            # THE VERIFIED FACT MUST BIND, or it is a note in a file. models.py exists to be "the single
            # place that knows each model family's quirks and APPLIES them", and its docstring names this
            # exact failure: "'gpt-5 wants reasoning=none' sitting in memory while a call burns its whole
            # budget on reasoning and returns empty". Measured: gpt-5.5 returned EMPTY on 2 of 53 validation
            # calls for precisely that reason, while models.py had carried reasoning='none' for it all along.
            #
            # This is not an invented default. It is a RECORDED value with provenance — either a verified
            # family fact or one an A/B wrote via models.add_fact() (kimi-k3='auto', glm-5.2='high' came
            # from a measured run). An explicit caller argument still wins over both.
            #
            # THE LOOKUP ITSELF LIVES IN models.apply_call_params AND NOWHERE ELSE. This block used to carry
            # its own copy of it, which is how a fact store ends up applying to some calls and not others.
            # The dialect is passed explicitly because this branch KNOWS it is speaking Chat Completions,
            # while the model name alone does not: kimi-k3 and glm-5.2 match no family rule, so inferring the
            # shape from the name would answer '?' and drop their measured facts on the floor.
            if reasoning:
                _eff_requested = reasoning
                try:                                       # STANDARD ordinal (minimal|low|medium|high) → this model's
                    from ... import models as _mfn           # VERIFIED reasoning_effort value (only the floor varies per model)
                    _eff = _mfn.normalize_reasoning(raw, reasoning)
                except Exception:
                    _eff = reasoning
                if _eff is None:
                    _eff_unhonored = True
                    base.setdefault("dropped", []).append("reasoning_effort")
                    base.setdefault("dropped_why", {})["reasoning_effort"] = "catalog records reasoning effort as unsupported"
                if _eff is not None:
                    okw["reasoning_effort"] = _eff         # explicit caller argument: applied, then respected
                    # GUARDRAIL A — HONOR OR REFUSE, NEVER SILENTLY DROP AN EXPLICIT EFFORT PIN. A caller's 'minimal' is
                    # a COST pin; on a model whose verified floor is not 'minimal' (gpt-5.x floor='none') it is remapped
                    # to that floor, and if the model STILL reasons at the floor (reasons_by_default) the pin buys NO
                    # saving — the model burns thousands of reasoning tokens exactly as if unpinned (measured: gpt-5.5
                    # 'none' → ~4,249 out tok / $0.13 vs gpt-5-mini honored 'minimal' → 121 tok, the $45 warden
                    # overspend). A control the caller set that silently does nothing reads as safe and is not, so SAY
                    # SO loudly and record it (docs/GUARDRAILS_reasoning_overspend.md §A). Never guesses a value — only
                    # surfaces facts models.py already holds (the floor + reasons_by_default) plus the caller's pin.
                    _eff_requested = reasoning     # what the caller asked for — surfaced per-call so spendrails/warden can read it
                    try:
                        from ... import models as _mA
                        import spendguard.manage.admission.admission_accessors as _bgeff
                        if str(reasoning).strip().lower() == "minimal" and _eff != "minimal" \
                                and _mA.reasons_by_default(raw):
                            _eff_unhonored = True    # the pin could not be honored (per-call flag → a caller can abort on it)
                            _bgeff.resolve_note_unhonored_effort(raw, "minimal", _eff)   # records first, then best-effort warns;
                            #                                                      never raises, so the trace is reliable
                    except Exception as _eA:
                        # Advisory-only — the call proceeds (guardrail D's cap + the ledger's real-spend record for
                        # reconcile are the load-bearing controls) — but NEVER silent: a guardrail that vanished without
                        # a trace is the very anti-pattern this fixes, so say the SURFACE degraded, loudly (itself
                        # guarded so a broken stderr can't turn a degraded surface into a broken call).
                        try:
                            import sys as _sA
                            print("[spendguard] guardrail-A effort-honor check errored (%s) on %s — the call proceeds; "
                                  "confirm the '%s' pin via the ledger" % (type(_eA).__name__, raw, reasoning),
                                  file=_sA.stderr)
                        except Exception:
                            pass
                    # GUARDRAIL A — HONOR OR AUTOTRANSLATE, NEVER SILENTLY DROP AN EFFORT PIN, NEVER CRASH THE CALL.
                    # 'minimal' is ALREADY remapped above to this model's floor (_eff) and applied to the wire. When the
                    # model still REASONS at that floor the pin buys no saving — so the mismatch is RECORDED loudly
                    # (note_unhonored_effort above + this notice + the ledger's real-effort row + guardrail-D's dollar
                    # cap). THAT recording — not a refusal — is the doctrine's "never silent" requirement
                    # (docs/GUARDRAILS_reasoning_overspend.md §A). spendguard AUTOTRANSLATES the requested effort to what
                    # the model can express and PROCEEDS: refusing a caller's MODEL confinement over an effort the model
                    # simply cannot represent is user-hostile — the old raise crashed EVERY commit's precommit review
                    # while a plan was on overage (advisor_model → gpt-5.6-sol, which floors 'minimal'). A caller that
                    # needs EXACT effort (a measurement) reads the recorded requested!=applied and discards; the default
                    # is to translate and proceed. `_internal_pin` (fan/tier confinement) floored here already; a direct
                    # no_substitution / metered_only now floors the SAME way, keeping effort PATH-INDEPENDENT.
                    if _eff_unhonored and _no_sub and not _internal_pin:
                        try:
                            import sys as _sT
                            print("[spendguard] reasoning=%r is not expressible by %s (floored to %r, which still reasons) "
                                  "— AUTOTRANSLATED to the floor and proceeding; the applied effort is recorded, not silent."
                                  % (reasoning, raw, _eff), file=_sT.stderr)
                        except Exception:
                            pass
            from spendguard.manage.admission.billed_ceiling_scope import acceptance_single_send_active
            if not acceptance_single_send_active():
                okw["max_tokens"] = max_tokens           # neutral internal spelling; catalog authority normalizes the wire key
            try:
                from ... import models as _mf
                _mf.apply_call_params(raw, okw, dialect="openai")
            except Exception:
                pass                                        # a missing fact store must not break the call
            # MEASUREMENT DETERMINISM — forward the APPLIED (provider-honored) knobs to the OpenAI-compat request, AFTER
            # apply_call_params so an explicit measurement knob WINS over any model-default param. The applied/dropped
            # split was decided once by generation_support (SSOT) — the same set the anthropic branch applies — so the
            # control surface is identical across vendors. Sending temperature=0 (+ seed) collapses the run-to-run band
            # a lane leaves uncontrolled.
            for _gk, _gv in _gen_applied.items():
                okw[_gk] = _gv
            # WALL-CLOCK BOUND for this OpenAI-compat generation. The SDK's httpx timeout is PER-READ, so a long or
            # slow high-reasoning body (kimi-k3 on moonshot, glm on z.ai) trickles under the read window while total
            # elapsed sails past the deadline — wedging the caller's queue with a call `timeout_s` never bounded. Run
            # each completion on a daemon worker, join at timeout_s, and on timeout CLOSE the client (tears down the
            # connection → cancels the request, stops further billing) and raise _CallDeadline. Finishes in time →
            # the full completion, so usage/cost stay EXACT (no streaming, no token-count guess). Every create() in
            # the ladder below goes through this, so no provider call on this path can outlive the caller's deadline.
            # SUCCESS-HEADER LEARNING: read the vendor's rate-limit headers off the SUCCESSFUL response (they ride
            # x-ratelimit-limit-* on every response, not only the 429) so the governor paces it BEFORE it ever 429s.
            # with_raw_response gives the headers + a .parse() to the same completion; a client without it (or a compat
            # endpoint that omits the headers) transparently falls back to the plain create, and learning is a no-op.
            _wraw = getattr(c.chat.completions, "with_raw_response", None)
            _raw_create = _wraw.create if _wraw is not None else c.chat.completions.create
            def _finish_create(_res):
                if _wraw is None:
                    return _res                          # plain create already returns the PARSED completion
                _learn_success_limits(prov, _res)        # _res is the RAW wrapper → learn its headers, then parse
                return _res.parse()
            def _bounded_create(**cw):
                nonlocal timeout_s
                state = _applied_deadline_context.get()
                if state is not None and state["deadline_at"] is not None:
                    timeout_s = state["deadline_at"] - time.monotonic()
                    if timeout_s <= 0:
                        raise _CallDeadline("whole-call deadline exhausted before provider attempt")
                with _record_deadline_attempt("provider", prov, timeout_s):
                    return _bounded_create_attempt(**cw)

            def _bounded_create_attempt(**cw):
                if not timeout_s:
                    return _finish_create(_execution_accessors.admit_prepared_provider_call(
                        _raw_create, paid_provider_request=True, **cw))
                _box = {}
                from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
                _opctx = dict(_call_corpus_accessors.resolve_calls_current() or {})          # CARRY intent/chain + caller across the daemon boundary
                _ocaller = _call_corpus_accessors.resolve_calls_caller()                     #   (see the anthropic branch): the gated SDK / http_capture
                #   records this call FROM the daemon, whose context is EMPTY and whose stack is threading.py:run —
                #   without this the metered row lands intent=None + caller=threading.py:run. caller() resolved HERE.
                def _worker():
                    try:
                        _call_corpus_accessors.resolve_calls_set_context(intent=_opctx.get("intent"), chain=_opctx.get("chain"),
                                          who=_opctx.get("who") or _ocaller,
                                          call_class=_opctx.get("call_class"),
                                          origin_session=_opctx.get("origin_session"),
                                          requested_model=_opctx.get("requested_model"),
                                          redirect_reason=_opctx.get("redirect_reason"),
                                          resolved_lane=_opctx.get("resolved_lane"),
                                          measurement=_opctx.get("measurement"))
                    except Exception:
                        pass
                    try:
                        _box["r"] = _execution_accessors.admit_prepared_provider_call(
                            _raw_create, paid_provider_request=True, **cw)
                    except BaseException as _be:              # capture ALL (incl. a close-induced error); main thread decides
                        _box["e"] = _be
                _worker_context = contextvars.copy_context()
                _th = threading.Thread(target=lambda: _worker_context.run(_worker), daemon=True)
                _th.start()
                _th.join(float(timeout_s))
                if _th.is_alive():
                    try:
                        c.close()                            # cancel the in-flight request (best-effort billing stop)
                    except Exception:
                        pass
                    try:
                        import spendguard.manage.admission.admission_accessors as _bg_dc     # #3: cut MID-generation → provider bills what it generated
                        _bg_dc.resolve_note_deadline_cancel(model, timeout_s)   # (reasoning tokens → nothing), invisible to the
                    except (ImportError, AttributeError):     # local ledger. Surface it; note_deadline_cancel never raises.
                        pass
                    raise _CallDeadline("deadline_exceeded: no completion within %.0fs (wall-clock)" % float(timeout_s))
                if "e" in _box:
                    raise _box["e"]                          # a real error (e.g. a param 400) → the ladder handles it
                return _finish_create(_box["r"])
            # ONE param-name authority (models.tokens_param) — the Batch door reads the SAME function via
            # apply_call_params, so the primary send can never drift from it again (the gpt-6.1-sol 400 storm). The
            # heal ladder below still tries the other spelling if the provider rejects this one.
            t0 = time.monotonic()
            try:                                              # chat dialect → max_completion_tokens; ladder heals exceptions
                r = _bounded_create(**okw)
            except Exception as e:
                # WHICH PARAMETER, FROM THE TYPED FIELD — not from the message text. These branches matched
                # `"response_format" in str(e)` and `"reasoning_effort" in str(e)`, so an error that merely
                # MENTIONED a parameter (a validation error listing the whole request, a message quoting the
                # body back) took the retry path and silently dropped a parameter the caller asked for —
                # and the schema being dropped is precisely how "required" fields come back as zeros.
                from ... import models as _mp
                import spendguard.manage.admission.admission_accessors as _og
                if isinstance(e, _CallDeadline):
                    raise                                   # a WALL-CLOCK deadline HALTS — it is a timeout, not a param to drop
                if isinstance(e, _og.resolve_deliberate_stop_types()):
                    raise                                   # a spend refusal / deadline must NOT enter the retry ladder
                from . import vendor_call as _model_error_vendor
                if _model_error_vendor.is_model_not_found_result(e):
                    raise                                   # parameter healing cannot repair a missing model
                if _adapter_healing_refused_after_admission(e):
                    raise                                   # unknown outcome: no second write
                _bad = _mp._rejected_param(e)
                # THE LADDER. Each rung removes ONE optional thing and retries. Which rung to take comes
                # from the provider's typed `param` when it supplies one; when it supplies none there is
                # nothing to read, so every applicable rung is tried in a fixed order.
                #
                # What this replaces: four branches that each asked whether a phrase appeared in the
                # error MESSAGE. That is a judgement about free text, and it was wrong in both directions
                # — an error merely quoting the request body back took a retry path and silently dropped a
                # parameter the caller asked for (a dropped schema is how "required" fields return as
                # zeros), while a rejection worded differently fell through to `raise`. Trying the rungs is
                # not a guess about meaning: it is bounded, it is recorded, and the outcome of the retry —
                # not the wording of a sentence — decides what was actually wrong.
                _GENERATION_KNOBS = ("temperature", "top_p", "seed")
                _RUNGS = ("reasoning_effort", "_token_dialect", "_token_budget")
                if _bad in _GENERATION_KNOBS:
                    # A generation knob the provider TYPED as the rejected param (read from the fixed-shape
                    # error envelope by _rejected_param, never from the message prose) gets its own heal
                    # path. It must never enter the generic ladder: that would try the legacy max_tokens
                    # dialect even though the catalog-selected max_completion_tokens spelling already
                    # reached the provider — the misleading secondary error the prior attempts chased.
                    _ladder = ("_generation_knob",)
                elif _bad in ("response_format", "json_schema"):
                    _ladder = ("response_format",)
                elif _bad == "reasoning_effort":
                    _ladder = ("reasoning_effort",)
                elif _bad in ("max_tokens", "max_completion_tokens"):
                    # Either the wrong spelling for this endpoint, or a budget above what it allows. Try the
                    # spelling first (free), then walk the budget down.
                    _ladder = ("_token_dialect", "_token_budget")
                else:
                    # An untyped 400 can be a response_format rejection. A successful
                    # prompt-only resend establishes that fact for this model and route.
                    _ladder = (("response_format",) + _RUNGS
                               if schema is not None and "response_format" in okw
                               and getattr(e, "status_code", None) == HTTPStatus.BAD_REQUEST
                               else _RUNGS)
                r = None
                _last = e
                def _bounded_create_with_catalog_output_cap(output_budget, output_cap_param=None):
                    """Retry with one output-cap key, preserving the catalog's selected dialect by default."""
                    retry_kwargs = dict(okw)
                    catalog_output_cap_param = _mf.tokens_param(raw, dialect="openai")
                    retry_kwargs.pop(catalog_output_cap_param, None)
                    selected_output_cap_param = output_cap_param or catalog_output_cap_param
                    retry_kwargs[selected_output_cap_param] = output_budget
                    _retry_token = _execution_accessors.provider_retry_evidence.set(_last)
                    try:
                        return _bounded_create(**retry_kwargs)
                    finally:
                        _execution_accessors.provider_retry_evidence.reset(_retry_token)
                for _rung in _ladder:
                    if _adapter_healing_refused_after_admission(_last):
                        raise _last
                    if _rung == "_generation_knob":
                        # Generation knobs (temperature/top_p/seed) are optional measurement controls, not
                        # caller-critical shape like response_format/schema, so dropping one degrades a
                        # measurement gracefully rather than corrupting output. Whether the provider-named
                        # knob was actually the cause is decided by the RETRY OUTCOME, never by reading the
                        # error's prose (repo doctrine; see _rejected_param): drop the typed knob and retry.
                        # Only a SUCCESSFUL retry proves the knob was the cause — then (and only then) learn
                        # the model fact, warn, and surface the drop on the result. If the retry still fails
                        # for another reason, surface that error unchanged and learn nothing. Loop so an
                        # endpoint that rejects several knobs independently drops each the provider names.
                        _dropped_knobs = {}
                        while True:
                            if _adapter_healing_refused_after_admission(_last):
                                raise _last
                            _rejected_knob = _mp._rejected_param(_last)
                            if _rejected_knob not in _GENERATION_KNOBS or _rejected_knob not in okw:
                                # No present generation knob is being rejected any more: either the cause
                                # was never a gen knob, or a different cause remains after our drops. Learn
                                # nothing from a failure we did not resolve; surface it.
                                raise _last
                            _dropped_knobs[_rejected_knob] = okw.pop(_rejected_knob)
                            try:
                                r = _bounded_create_with_catalog_output_cap(max_tokens)
                            except Exception as e2:
                                if isinstance(e2, _CallDeadline) or isinstance(
                                        e2, _og.resolve_deliberate_stop_types()):
                                    raise                   # a deadline / deliberate stop HALTS
                                _last = e2                  # try the next provider-named knob, if any
                                continue
                            # Retry SUCCEEDED with the rejected knob(s) removed → each was a real cause.
                            _healed_gen_dropped = dict(base.get("gen_params_dropped") or {})
                            for _k, _v in _dropped_knobs.items():
                                _mp.mark_gen_unsupported(raw, _k, reason="provider-400")
                                _gen_applied.pop(_k, None)
                                _healed_gen_dropped[_k] = _v
                            base["gen_params_applied"] = _gen_applied or None
                            base["gen_params_dropped"] = _healed_gen_dropped
                            config.warn_once(
                                "[spendguard] %s/%s rejected measurement knob(s) %s — DROPPED and learned "
                                "as unsupported. Recorded on the result as gen_params_dropped."
                                % (prov, raw, ",".join(sorted(_dropped_knobs))))
                            break
                        break
                    if _rung == "_token_budget":
                        # THE FLOOR IS HIGH, AND SOME MODELS CANNOT TAKE IT. Sending 32K to a model whose
                        # maximum output is 8192 is a 400. Rather than hardcode a per-model ceiling — a
                        # provider fact I would be guessing at, and one that changes — halve until the
                        # provider accepts, then record what it accepted as a learned fact so the next call
                        # starts there. The provider is the source of truth about its own limits.
                        r = _heal_token_budget(
                            lambda b: _bounded_create_with_catalog_output_cap(b), max_tokens, raw)
                        if r is not None:
                            break                          # accepted at a plausible budget → learned + done
                        continue                           # nothing above the floor worked → try the next rung
                    if _rung == "_token_dialect":
                        # Older endpoints take max_tokens, gpt-5+ take max_completion_tokens. A dialect
                        # difference, not a capability one — nothing is dropped, the other spelling is used.
                        try:
                            r = _bounded_create_with_catalog_output_cap(max_tokens, "max_tokens")
                            break
                        except Exception as e2:
                            if isinstance(e2, (_CallDeadline, *_og.resolve_deliberate_stop_types())):
                                raise                        # a wall-clock deadline HALTS — do not walk to the next rung
                            _last = e2
                            continue
                    if _rung == "reasoning_effort" and "reasoning_effort" in okw and not getattr(_heal_guard, "on", False):
                        # HEAL before dropping: the endpoint rejected this effort, but the caller asked for a TIER —
                        # discover a value it accepts that preserves that tier (gpt-5.4-nano: 'minimal'→'none'),
                        # retry, and on success mark it VERIFIED so every later call (and normalize_reasoning, which
                        # a batch builder reads) sends the right value with no 400. Only if healing finds nothing do
                        # we fall through to the drop below (degrade to the model's default effort). Skipped while
                        # discover_efforts is probing (_heal_guard) — a probe must be DROPPED so it reads as rejected.
                        from ... import models as _mh
                        import spendguard.manage.admission.admission_accessors as _hg
                        _pre = okw.get("reasoning_effort")
                        if _mh.heal_reasoning(raw, okw, e):
                            try:
                                r = _bounded_create_with_catalog_output_cap(max_tokens)
                                _mh.confirm_reasoning(raw, okw)      # the healed value WORKED → promote it to verified
                                import sys as _sh
                                print(f"[spendguard] {prov}/{raw} rejected reasoning_effort={_pre!r} → healed to "
                                      f"{okw.get('reasoning_effort')!r} (learned; kept the requested tier).", file=_sh.stderr)
                                break
                            except Exception as e2:
                                if isinstance(e2, _CallDeadline) or isinstance(e2, _hg.resolve_deliberate_stop_types()):
                                    raise                    # a wall-clock deadline / spend refusal HALTS — never a drop
                                if (_adapter_provider_already_admitted()
                                        and not _execution_accessors.provider_definitely_not_executed(e2)):
                                    raise
                                okw["reasoning_effort"] = _pre   # heal's value also failed → restore, fall to the drop
                                _last = e2
                    if _rung not in okw:
                        continue                          # not sent, so it cannot be what was refused
                    _saved = okw.pop(_rung)
                    if _rung == "response_format" and schema is not None:
                        from .schema import rejected_schema_retry_fields
                        _retry_fields = rejected_schema_retry_fields(_schema_kind(prov), raw, "chat", schema)
                        _prompt_fallback = _retry_fields.pop("_schema_prompt")
                        okw.update({key: value for key, value in _retry_fields.items() if not key.startswith("_")})
                        _retry_msgs = [dict(message) for message in okw["messages"]]
                        if _retry_msgs and _retry_msgs[0].get("role") == "system":
                            _retry_msgs[0]["content"] += "\n\n" + _prompt_fallback
                        else:
                            _retry_msgs.insert(0, {"role": "system", "content": _prompt_fallback})
                        okw["messages"] = _retry_msgs
                    try:
                        r = _bounded_create_with_catalog_output_cap(max_tokens)
                        # SAY SO. A silently-dropped parameter makes the call succeed and makes any probe
                        # of "does this endpoint support X" answer yes — the fallback that keeps the system
                        # robust is exactly what blinds discovery. Recorded on the result so a caller can
                        # tell "it worked" from "it worked WITHOUT what you asked for".
                        base.setdefault("dropped", []).append(_rung)
                        # KEEP THE PROVIDER'S REASON ON THE RESULT, WHOLE. The stderr line below clips it to 70
                        # chars, which was exactly enough to read "Invalid schema for response_f…" and not the
                        # sentence after it that named the limit and the count. A caller diagnosing why its
                        # strict schema keeps being dropped needs the text the provider actually sent, not a
                        # prefix that stops before the diagnosis.
                        base.setdefault("dropped_why", {})[_rung] = str(e)
                        if _rung == "reasoning_effort":
                            _eff_unhonored = True
                        if _rung == "response_format":
                            from .schema import remember_rejected_vendor_format
                            remember_rejected_vendor_format("openai" if prov == "openai" else "compat", raw, "chat")
                            import sys as _s
                            print(f"[spendguard] {prov}/{raw} rejected response_format ({str(e)[:70]}) — "
                                  f"using recorded fallback; output_contract still validates (full reason on the "
                                  f"result under dropped_why).", file=_s.stderr)
                        break
                    except Exception as e2:
                        if isinstance(e2, (_CallDeadline, *_og.resolve_deliberate_stop_types())):
                            raise                        # a wall-clock deadline HALTS — do not try the next rung
                        okw[_rung] = _saved               # that rung was not the problem — put it back
                        if _rung == "response_format" and schema is not None:
                            okw["messages"] = msgs
                            raise
                        _last = e2
                if r is None:
                    raise _last
            text = r.choices[0].message.content
            _reply_refusal = getattr(r.choices[0].message, "refusal", None)
            _effort_sent = okw.get("reasoning_effort")   # okw is final here (post heal/drop) — the effort truly sent
            in_tok, out_tok = r.usage.prompt_tokens, getattr(r.usage, "completion_tokens", None)
            try:                                              # OpenAI auto-caches identical prefixes ≥1024 tok; unlike
                _ptd = getattr(r.usage, "prompt_tokens_details", None)   # Anthropic, prompt_tokens ALREADY INCLUDES the
                _cache_read = int(getattr(_ptd, "cached_tokens", 0) or 0) if _ptd else 0   # cached read (no add), and there
            except Exception:                                 # is no separate write charge (_cache_write stays 0).
                _cache_read = 0
            _finish = getattr(r.choices[0], "finish_reason", None)     # "length" when it hit the cap
        dt = time.monotonic() - t0
        try:
            # provider=prov: this is the RECORDED cost — a bare id hosted by several vendors must price to THIS vendor, not a guess
            cost = pricing.realtime_cost(raw, in_tok, out_tok, cached_in_tok=_cache_read, cache_creation_tok=_cache_write, provider=prov)
        except Exception:
            cost = None  # model not in price table → shown as n/a
        _incomplete_finishes = frozenset(("length", "max_tokens", "MAX_TOKENS", "pause_turn",
                                         "model_context_window_exceeded"))
        _result_error_type = None
        if _finish in _incomplete_finishes:
            _anthropic_reply_error = "CutOffReply: provider finished with %s" % _finish
            _result_error_type = "CutOffReply"
        elif _finish in ("refusal", "content_filter", "SAFETY") or (prov != "anthropic" and _reply_refusal):
            _anthropic_reply_error = "RefusedReply: %s" % (_reply_refusal if prov != "anthropic" else _finish)
            _result_error_type = "RefusedReply"
        if schema is not None and _anthropic_reply_error is None:
            from ... import output_contract as _original_contract
            from .schema import drop_openai_optional_nulls
            _parsed, _salvaged = _original_contract.as_obj_lenient(text)
            if prov == "openai" and isinstance(_parsed, dict):
                _parsed = drop_openai_optional_nulls(_parsed, schema)
                text = json.dumps(_parsed, ensure_ascii=False)
            _shape_ok, _, _shape_why = _original_contract.check_item(text, schema)
            if not _shape_ok:
                _anthropic_reply_error = "Original schema violation: " + _shape_why
                _anthropic_schema_violation = True
                _result_error_type = "SchemaViolation"
        from ...manage.admission.admission_accessors import resolve_retained_usage_record as retained_usage_record
        return {**base, **retained_usage_record(m if spec["kind"] == "anthropic" else r),
                "text": text, "in_tok": in_tok, "out_tok": out_tok, "latency": dt, "cost": cost,
                "cache_read_tok": _cache_read, "cache_write_tok": _cache_write,   # prompt-cache usage (feeds the receipt + reconcile)
                "effort": _effort_sent,   # the reasoning_effort ACTUALLY sent (post heal/drop) = chosen_effort — the metered
                #                           twin of the lane's applied-effort, so a pinned/metered_only row is verifiable
                # GUARDRAIL A per-call surface: the caller's requested tier, the effort truly chosen, and whether the pin
                # could NOT be honored — so spendrails/warden can READ and ABORT on it per call, not just via the counter.
                "requested_effort": _eff_requested, "chosen_effort": _effort_sent, "effort_unhonored": _eff_unhonored,
                "setting_warnings": base.get("dropped_why", {}),
                "finish_reason": _finish, "executor": "api", "error": _anthropic_reply_error,
                "error_type": _result_error_type,
                "schema_fallback_reason": _anthropic_schema_fallback_reason,
                "schema_violation": _anthropic_schema_violation}   # metered API path
    except Exception as e:
        # A DELIBERATE STOP (a spend refusal like EffortNotHonored, a drawn-on-purpose deadline, a containment stop)
        # must PROPAGATE out of the metered path — never be swallowed into the {error, error_type} dict below, which a
        # caller can fail-open on (the deliberate-refusal doctrine). This is the metered twin of the lane path's re-raise
        # (_call_lane @ L2018) and the 429-learn re-raise just below; the catch-all was the one remaining hole.
        import spendguard.manage.admission.admission_accessors as _gds
        if _gds.resolve_is_deliberate_stop(e):
            raise
        # error_type is the exception CLASS name — a structured signal (like an HTTP status or sqlite_errorname),
        # NOT the message prose. vendor_call uses it to tell a deadline (the vendor didn't answer in the budget:
        # APITimeoutError / ReadTimeout) from a transport fault (the connection broke / was refused), so the
        # coverage report can say WHY a vendor didn't answer instead of lumping both under transport_error.
        _status, _perr, _retry = _exc_detail(e)
        _failure_kind = _exception_failure_kind(e, _status)
        if _failure_kind == FAILURE_KIND_CLIENT_BUG:
            import spendguard.manage.admission.admission_accessors as _rejected_call_accessors
            _rejected_call_accessors.resolve_record_rejected_provider_call_event(
                prov, raw, _failure_kind, _status, intent=intent)
        if _status in (429, 529):                       # a provider rate limit / overload → PACE the governor when the
            try:                                        # vendor sent its limit headers (tpm/rpm + Retry-After). We do NOT
                from ... import dispatch as _dispatch     # subtype the 429 here — guessing connection-vs-token from header
                _tpm_seen, _rpm_seen = _ratelimit_from_resp(getattr(e, "response", None))   # presence is a meaning call;
                try:                                    # the CONGESTION backoff (shrink the concurrency window) is applied
                    _ra_s = float(_retry) if _retry else None   # UNIFORMLY to ANY 429 in _call_guarded, and tpm/rpm pacing
                except (TypeError, ValueError):         # simply rides the header when present (both can apply).
                    _ra_s = None
                _dispatch.learn_rate_limit(prov, tpm=_tpm_seen, rpm=_rpm_seen, retry_after_s=_ra_s,
                                           source=f"{_status}-header")
            except Exception as _le:
                import spendguard.manage.admission.admission_accessors as _lg
                if _lg.resolve_is_deliberate_stop(_le):         # a propagated spend refusal / deadline is NEVER swallowed
                    raise
                # else best-effort: a transient learn failure never turns the 429 result into a crash
        from ... import models as send_model_catalog
        from ...manage.admission.admission_accessors import resolve_account_provider_error_usage as account_provider_error_usage
        charged_usage = account_provider_error_usage(e, raw, locals().get("kw", {}))
        # TRANSPARENT TO THE CONSUMER: this is the metered API path (a lane miss/error is returned earlier with
        # executor=<lane>), so say `executor="api"` — a caller can now tell lane-vs-API from the result alone.
        # `cause` surfaces the real reason behind a generic wrapper (e.g. 'Connection error.' ← 'ConnectTimeout').
        return {**base, **charged_usage, "latency": time.monotonic() - t0 if t0 is not None else None,
                "error": str(e), "error_type": type(e).__name__,
                "error_module": type(e).__module__, "error_origin": _exception_origin_frame(e),
                "failure_kind": _failure_kind,
                "status_code": _status, "provider_error": _perr, "error_code": getattr(e, "code", None), "retry_after": _retry,
                "rejected_param": send_model_catalog._rejected_param(e),
                "executor": "api", "cause": _exc_cause(e)}


# ── a COMPLETE answer, or an explicit UNKNOWN — never a truncated body ───────────────────────────────────
# INPUT TWIN: this section guards the OUTPUT (a reply is never read as short when it was truncated). The mirror
# guard on the INPUT lives in llm_files.attach_whole — a prompt never silently carries a truncated FILE — and is
# reachable through call(files=[…]) above. The two are meant to be read together: same discipline, both ends.
# THE OUTPUT FLOOR, AND WHY IT IS NOT A PREDICTION.
#
# AXIS NOTE (read this before quoting 32k anywhere): TOKEN_FLOOR is an OUTPUT number — the reply budget. It is
# INDEPENDENT of the input. A large prompt never lowers it, and it never limits how much INPUT may be sent;
# input is bounded separately by the model's input window (pricing.max_input_tokens). There is no input default
# of any size — an unmeasured input is not capped at 32k or anything else. Do not describe this as an input cap.
#
# A cap has never controlled cost — you are billed for the tokens GENERATED, so an unused budget is free and
# a low budget saves exactly nothing. All a cap can do is destroy the answer. Every attempt to be clever
# about this number has cost money rather than saved it, because a truncated reply is a call you paid for
# and cannot use, and then you pay again for the retry.
#
# Predicting it from measured output is worse than it looks. On reasoning models (gpt-5/o-series) the hidden
# reasoning tokens are billed against max_tokens, and a measured p99 of VISIBLE output never saw them — so
# the prediction is systematically low on exactly the models that need the most room. A 4000-token budget
# spent entirely on reasoning returns a well-formed response whose text is "".
#
# So: start at the floor and let a measurement raise it, never lower it. The prediction can only add.
# DEFENSIVE read of the SSOT. pricing.OUTPUT_FLOOR (32K) is the one home; this re-exports it. But it is read at MODULE
# LOAD, so a SKEWED install (a newer adapters.py against an older pricing.py that predates OUTPUT_FLOOR) made a bare
# `pricing.OUTPUT_FLOOR` raise AttributeError at IMPORT — taking down EVERY path that imports adapters, not just the
# one needing the floor. That is how a version skew became a TOTAL outage of the health surface (`spendguard_health`
# returned {"error": "AttributeError: ... no attribute 'OUTPUT_FLOOR'"}). getattr degrades the skew to the documented
# floor so the import survives; the literal is used ONLY when the SSOT is unreachable, and the skew is made VISIBLE
# (warn-once) rather than silent. SSOT is still pricing.OUTPUT_FLOOR whenever it is present.
if not hasattr(pricing, "OUTPUT_FLOOR"):
    try:
        config.warn_once("[spendguard] pricing.OUTPUT_FLOOR is missing — stale/skewed install (pricing older than "
                         "adapters). Using the 32K output floor default; update llm-spendguard so they match.")
    except Exception:
        pass
# The auto-heal LEARNS a model's output ceiling by halving until the provider accepts a budget. Below this floor a
# "success" is NOT evidence of a real output limit — no chat model caps output in the hundreds — it is a NON-budget
# 400 (a malformed request, a transient error) that merely happened to pass at a tiny budget. Recording that value
# POISONS the model's max_output for every future call (MEASURED: gpt-5-mini learned max_output=7, clamping the whole
# class to a ~7-token budget → 51% truncation). So the halving never learns a ceiling below this floor.
_MIN_LEARNED_MAX_OUTPUT = 1_024


REASONING_VISIBLE_RESERVE = 1024
BOUNDED_REASONING_OUTPUT_FLOOR = TOKEN_FLOOR   # the bounded-reasoning floor IS the output floor; reuse the skew-safe
#                                                constant above (never a bare pricing.OUTPUT_FLOOR — it crashes a stale import)


def output_budget(model, requested=None, internal_tiny=False, vendor=None, bounded_structured=False):
    """CANONICAL HOME for the OUTPUT max_tokens SENT on a call (docs/CANONICAL_CONCERNS.json: output_budget). No caller
    decides this — spendguard does. The budget IS the model's CEILING (pricing.output_ceiling: the real published max, or
    the 32K OUTPUT_FLOOR when unknown). Why: max_output is a CEILING billed on ACTUAL tokens generated — a high ceiling
    costs nothing and the ONLY failure mode is one set too LOW, which truncates a real answer. So a caller's `requested`
    max_tokens is IGNORED for a normal call; the ceiling already covers every output up to the model's real maximum, so
    there is no reasoning-empty, no structured-JSON-cut, no poison-clamp. Sizing the EXPECTED output for a cost estimate
    is a DIFFERENT concern (expected_output.expect) — never conflate the two: this is the ceiling, that is the guess.

    The ONE exception is an INTERNAL, deliberately-tiny call (`internal_tiny`: a connectivity / resolver / heal probe that
    wants a small bounded response) — it keeps its own `requested` value, still clamped to the ceiling so it can never
    exceed the model max. A provider that couples input+output against one context window and refuses the full ceiling is
    recovered by _call_guarded's downward heal — which halves the OUTPUT budget, never the INPUT (input is refused, not
    clipped, by _input_fits). `vendor` may be passed when the caller already knows it (the catalog ceiling tier)."""
    if vendor is None:
        try:
            vendor = provider_for(model)
        except Exception:
            vendor = None
    # Backstop = the 32K FLOOR (not MAX_TOKEN_CEILING): "if it is not published, the floor is 32000". A model with a
    # genuinely-published (or catalog) max returns THAT (even 128K); a model NOTHING knows returns the floor — the
    # conservative, no-truncation-below-floor default that is also safe for a no-heal lane (which can't recover a 400 on
    # an over-large budget). Publishing the real max (the price data) is how an unknown model earns a higher ceiling.
    ceiling = int(pricing.output_ceiling(vendor, model, TOKEN_FLOOR))
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    bounded_structured = bounded_structured or bool(_call_corpus_accessors.resolve_calls_current().get("bounded_structured"))
    if bounded_structured and not internal_tiny:
        from ... import models
        if models.reasons_by_default(model) or models.profile(model.split(":")[-1]).get("reasoning_effort_ok"):
            floor = int(config._cfg_get("bulkgate", "bounded_reasoning_output_floor", BOUNDED_REASONING_OUTPUT_FLOOR))
            import spendguard.manage.admission.admission_accessors as bulkgate
            required = max(floor, bulkgate.resolve__reasoning_out_estimate() + REASONING_VISIBLE_RESERVE)
            if ceiling < required:
                raise ValueError(f"{model}: output ceiling {ceiling} cannot reserve bounded reasoning budget {required}; "
                                 "use a model with more output headroom or lower reasoning effort")
    if internal_tiny and requested is not None:
        try:
            return max(1, min(int(requested), ceiling))   # a deliberate tiny probe: respect it, never exceed the ceiling
        except (TypeError, ValueError):
            return ceiling
    return ceiling                                          # normal call: the ceiling; the caller's request is ignored


def _heal_token_budget(create_fn, start_budget, model):
    """Provider refused `start_budget` as too large an OUTPUT budget: halve until it accepts, then LEARN the accepted
    value as the model's max_output so the next call starts there. Returns the successful response, or None if none
    succeeded ABOVE `_MIN_LEARNED_MAX_OUTPUT`.

    The floor is the whole point: a 400 from a NON-budget cause (a malformed request, a transient error) also lands
    here and gets halved, and recording the tiny value where it happened to pass POISONS the model's max_output for
    every future call (MEASURED: gpt-5-mini learned max_output=7, clamping the class to a ~7-token budget). Below the
    floor the problem is not the budget — stop, and never record. Extracted from the inline ladder so this invariant
    is unit-testable (tests/test_token_budget_heal_floor.py)."""
    _try = int(start_budget)
    for _ in range(6):                                 # 32K -> 1K is five halvings; bounded either way
        _try //= 2
        if _try < _MIN_LEARNED_MAX_OUTPUT:
            return None                                # not a real output ceiling → don't shrink further, don't learn
        try:
            r = create_fn(_try)
        except Exception as error:
            import spendguard.manage.admission.admission_accessors as _heal_admission
            if (_heal_admission.resolve_is_deliberate_stop(error)
                    or _adapter_healing_refused_after_admission(error)):
                raise
            continue                                   # still refused at this budget → keep halving
        try:
            from ... import models as _mm, pricing as _pr
            # PLAUSIBILITY GUARD: LEARN a ceiling ONLY for a model whose real limit is UNKNOWN to the catalog. When
            # the published limits cache already knows it, THAT is authoritative — a heal landing below it is a
            # transient artifact (a non-budget 400 that happened to clear at budget/2), which is exactly the
            # 2000/7 poison. _call_guarded already clamps to the published ceiling BEFORE the send, so a
            # published-known model should never reach a budget-400 here; if it does, never overwrite the real
            # number with the halved guess. (The floor above stops the too-LOW extreme; this stops the poison.)
            if not _pr.max_output_tokens(model):
                _mm.add_fact(model, "max_output_tokens", _try,
                             source="auto-heal(refused a larger budget; no published ceiling)", verified=True)
        except Exception:
            pass                                       # learning is a bonus; the call already succeeded
        return r
    return None


def _input_fits(model, prompt, system, images=None):
    """(ok, detail) — does the INPUT fit the model's INPUT window?

    INPUT AND OUTPUT ARE INDEPENDENT AXES — the point people and agents keep getting wrong, so it is said here
    plainly. This function looks at the INPUT ONLY, and bounds it by the model's INPUT limit (max_input_tokens).
    It does not read, set, or shrink the output budget (max_tokens); and the output budget never limits how much
    input you may send. The two are bounded by DIFFERENT model numbers — input by `max_input_tokens`, output by
    `max_output_tokens` — and a large input does NOT reduce the reply size, nor a large reply the allowed input.
    The ONLY coupling is physical: an input OVER the input window means the call cannot be MADE at all (the
    provider rejects the whole request), which is the sole reason an over-window input is refused here — not any
    output consideration.

    Two INDEPENDENT input bounds, whichever is stricter:
      1. THE MODEL'S INPUT WINDOW (`pricing.max_input_tokens`, tokens) — the real per-model max. A request over it
         is REJECTED by the provider (not clipped), so this is a rail, not a tuned number; counted with the same
         tokenizer the gate uses. Wired here so an over-window prompt is caught BEFORE it bills, with the real
         number, instead of relying on a provider 400.
      2. A MEASURED PROVIDER PAYLOAD CEILING (`vendor_call.input_limit`, CHARS) — kept as a STRICTER override where
         a provider enforces a size limit tighter than the token window (measured on Moonshot by bisection).

    UNMEASURED IS NOT UNLIMITED, but a guard that refuses every UNKNOWN model is useless — so unknown on BOTH
    passes (never silently, the detail says so). A swallow inside this guard is worse than anywhere else (it
    disables the very check whose presence the reader trusts), so the failure path says so OUT LOUD."""
    try:
        from ... import vendor_call, pricing
        vendor = provider_for(model)
        raw = model.split(":", 1)[1] if ":" in model else model
        text = (system or "") + "\n" + (prompt or "")
        # IMAGES add INPUT tokens the char short-circuit below cannot see (a photo is ~1.5k tokens with a tiny
        # text prompt), and they are counted by the PIXEL rule, not the text tokenizer — so add them explicitly.
        img_tok = _image_input_tokens(images, vendor, raw) if images else 0

        # 1) THE MODEL'S INPUT WINDOW (tokens) — independent of the output budget. Tokenize ONLY when the char
        # count could reach the window: a token is >= 1 char, so len(text) <= window ⇒ tokens <= window ⇒ it fits,
        # and small calls never pay for tokenization. Images force the tokenize (their tokens are not in `text`).
        win = pricing.max_input_tokens(raw)
        if win and (len(text) > int(win) or img_tok):
            try:
                from spendguard.manage.admission.admission_accessors import resolve__content_tokens as _content_tokens      # the exact tokenizer the gate already counts input with — one source
                tok = _content_tokens(text, provider=vendor, model=raw) + img_tok
            except Exception:
                tok = len(text) // 4 + img_tok         # rail fallback if the tokenizer is unavailable — the window still gets checked
            if tok > int(win):
                return False, (f"~{tok:,} input tokens exceed the model's {int(win):,}-token context window — "
                               f"split the input; a request over the window is rejected by the provider, not clipped")

        # 2) A MEASURED PROVIDER PAYLOAD CEILING (chars) — stricter override. record_input_limit's parameter is
        # `max_chars` (payload SIZE), so compare CHARS to it, never tokens (an earlier cut compared tokens to this
        # char limit and refused every payload ~4x too early — a guard that blocks correct work is a broken one).
        rec = vendor_call.input_limit(vendor, raw)
        lim = rec.get("max_chars") if isinstance(rec, dict) else rec
        if lim and len(text) > int(lim):
            return False, f"{len(text):,} chars exceed the measured payload ceiling of {int(lim):,} chars for this model"

        if not win and not lim:
            return True, "input window UNKNOWN for this model (unmeasured — not blocked, never silently unlimited)"
        return True, "input fits" + (f" · window {int(win):,} tok" if win else "") + (f" · ceiling {int(lim):,} ch" if lim else "")
    except Exception as e:
        # The guard failing is not the payload failing, so the call proceeds — the provider will reject an oversized
        # request itself (worse error, not a wrong answer). Said OUT LOUD: a silent "check unavailable" is
        # indistinguishable from "checked and fine", which is how this function once passed a payload unchecked.
        from ... import config as _cfg
        _cfg.warn_once(f"[spendguard] the input-size check FAILED for {model} ({type(e).__name__}: "
                       f"{str(e)[:60]}) — the payload was NOT checked. This is a bug in the check.")
        return True, f"input check unavailable ({type(e).__name__})"


def _call_guarded(model, prompt, max_tokens=None, sig=None, retries=2, **kw):
    """The input and output token guards, run on EVERY call. Not a helper anyone has to remember.

    TWO INDEPENDENT guards on TWO independent axes, and this is the place to internalise that: `_input_fits`
    bounds the INPUT by the model's input window (max_input_tokens); the max_tokens block below sets the OUTPUT
    budget from the OUTPUT ceiling (max_output) plus measurement. Neither reads the other — a big input never
    shrinks the output budget, and the output budget never limits the input. The input guard may REFUSE the call
    (an over-window input cannot be sent at all); it never trims the prompt, and it never touches the reply size.

    An earlier version of this was a sibling function (`call_complete`) that callers opted into, and the
    result was measurable within the hour: 1 of 9 judging scripts used it, and a name-review re-run reported
    40 of 79 groups "UNREVIEWED" that were in fact just truncated. Safety a caller must remember to ask for
    is safety that will be missing exactly when the call matters. Both guards now live on the one path
    everything already takes.
    """
    _no_sub = kw.pop("_no_sub", False)
    _share_excluded = tuple(kw.pop("_share_excluded", ()))
    _probe = kw.pop("_probe", False)                       # a reachability/connectivity probe: keep it tiny + fast,
    #                                                        never floored to reasoning headroom or grown on an empty
    import spendguard.manage.admission.admission_accessors as bulkgate
    # AUTO-APPLY the learned reasoning EFFORT for this (intent, model) — the effort twin of the reasoning-budget floor
    # below. ONLY when the caller set no explicit effort (an explicit reasoning always wins) and this is not a probe or
    # an internal resolver/heal call. A None fact leaves reasoning unset → the model's FAMILY FLOOR stands downstream
    # (models.apply_call_params), never a forced effort. The tier the effort bake-off measured cheapest-that-holds.
    if kw.get("reasoning") is None and not _probe and not getattr(_resolve_guard, "on", False) \
            and not getattr(_heal_guard, "on", False):
        try:
            from ... import models as _mte
            from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
            _eff_intent = (_call_corpus_accessors.resolve_calls_current() or {}).get("intent") or sig
            _learned_eff = _mte.effort_for(model, _eff_intent) if _eff_intent else None
            if _learned_eff:
                kw["reasoning"] = _learned_eff
        except Exception:
            pass                                           # a missing/broken fact store must never block the call
    # PROACTIVE LANE LOAD-BALANCING (Part 2): if this call's INTENT has a CONFIRMED substitute and the primary plan is
    # HOT while an acceptable substitute's plan is IDLE, run the substitute model instead — resolved through THIS same
    # guarded path (recursion), so the substitute gets its OWN output budget and input check, not the primary's. The
    # substitute is RECORDED as the model that answered (honesty), with substituted_from carrying the provenance.
    # Default OFF: no confirmed substitute for the intent → route_decision returns None → nothing changes.
    if not _no_sub and not getattr(_sub_guard, "on", False):
        try:
            from ... import lane_balance
            from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
            _sub, _why = lane_balance.route_decision(
                (_call_corpus_accessors.resolve_calls_current() or {}).get("intent"), model,
                prompt=prompt, system=kw.get("system"), **({"excluded": _share_excluded} if _share_excluded else {}))
            if _sub in _share_excluded:
                _sub, _why = None, "share-refused substitute excluded"
        except Exception:
            _sub, _why = None, ""
        if _sub and _sub != model:
            import sys as _sys
            _subkw = dict(kw)
            _adapt = None
            try:                                   # Stage 3: apply the RECORDED prompt adaptation for the target (mechanical)
                _adapt = lane_balance.adapted_system_for((_call_corpus_accessors.resolve_calls_current() or {}).get("intent"), _sub)
            except Exception:
                _adapt = None
            if _adapt is not None:
                _subkw["system"] = _adapt
            print(f"[spendguard] lane-balance: {_why} — running {_sub} in place of {model} "
                  f"(recorded as {_sub}{'; prompt adapted' if _adapt is not None else ''})", file=_sys.stderr)
            _sub_guard.on = True                   # one hop: the substitute must not itself substitute (proactive OR reactive)
            _shared_lane_quota_cost = _adapter_lane_quota_cost()
            try:
                from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
                _sub_lane = _LANES.get(provider_for(_sub), (None,))[0]
                with _call_corpus_accessors.resolve_calls_redirect_context(model, "load-balance: " + str(_why), _sub_lane):
                    r = _call_guarded(_sub, prompt, max_tokens=max_tokens, sig=sig, retries=retries,
                                      _no_sub=True, **_subkw)
            except bulkgate.resolve_plan_quota_refusal() as _se:
                _shared_lane_quota_cost.handle_alternative_plan_share(
                    error=_se, lane=_sub_lane, model=_sub, eligible_lanes=len({model, _sub}))
                _sub_guard.on = False
                return _call_guarded(model, prompt, max_tokens=max_tokens, sig=sig, retries=retries,
                                     _share_excluded=(*_share_excluded, _sub), **kw)
            except Exception as _se:               # a substitute that RAISES (transport/etc.) must not sink the call —
                import spendguard.manage.admission.admission_accessors as _gsub
                if _gsub.resolve_is_deliberate_stop(_se):  # …but a SpendGateRefused / deadline / containment HALTS: it is NEVER
                    raise                          # swallowed into a substitute error and continued on the original.
                r = {"error": f"substitute {_sub} raised: {type(_se).__name__}: {_se}",
                     "error_type": type(_se).__name__}
            finally:
                _sub_guard.on = False
            if not r.get("error"):
                return {**r, "substituted_from": model, "substitution": _why, "prompt_adapted": _adapt is not None}
            if _adapter_provider_already_admitted():
                return r
            # THE SUBSTITUTE FAILED (a non-deliberate error — a deliberate stop already re-raised above) — do NOT strand
            # the caller (7thsense 2026-09-25). The PROACTIVE bandit moved this work OFF the model the caller named onto
            # a substitute whose OWN metered fallback was unavailable on THIS box (no provider key / transport error),
            # and returning the substitute's error stranded a call the ORIGINAL model would have served — while a "lane
            # missed" outcome recovers, because THAT (reactive) path already falls back to the API. SHED the failed
            # (lane, model) arm briefly so this call's retries + the next few calls skip it (choose_arm and route_decision
            # both skip a cooling arm), then FALL THROUGH to run the ORIGINAL model here, guarded, with substitution OFF.
            try:
                _sfail_lane = _LANES.get(provider_for(_sub), (None,))[0]
                if _sfail_lane:
                    _lane_model_cool(_sfail_lane, _sub.split(":", 1)[1] if ":" in _sub else _sub)
            except Exception:
                pass
            print(f"[spendguard] lane-balance: substitute {_sub} FAILED ({str(r.get('error'))[:70]}) — shed it, "
                  f"running the ORIGINAL {model} so the call is not stranded", file=_sys.stderr)
            _no_sub = True                          # run the original ONCE here (no re-substitution), then fall through
    # MALFORMED-CONTRACT PREFLIGHT — refuse a broken `schema` BEFORE spending, the shape-side twin of the input-fits
    # bound below. A schema whose `required`/`nonempty` holds a non-string entry cannot be validated (the validator
    # would try to hash the entry as a dict key), so the model's reply — however good — would be discarded as a
    # schema_violation AFTER it is billed. The malformation is knowable from the schema ALONE, with no call, so catch it
    # here at $0 and attribute it to the CONTRACT (a caller bug), never to the model. (This guards a RARE caller-authored
    # bug; it does NOT fire on a valid UNION type like ["number","null"] — that was the healiom-investor-score loss and
    # is fixed in output_contract._check_schema, which now validates unions.) Deterministic FORMAT check, not a judgement.
    _schema_kw = kw.get("schema")
    if _schema_kw is not None:
        from ... import output_contract as _oc_wf
        _wf = _oc_wf.wellformed_contract(_schema_kw)
        if _wf:
            return {"provider": provider_for(model), "model": model, "text": None, "in_tok": 0, "out_tok": 0,
                    "latency": 0.0, "cost": None, "finish_reason": None, "truncated": None,
                    "error": f"malformed contract (schema): {_wf} — fix the schema; not sent (no spend)"}
    ok, detail = _input_fits(model, prompt, kw.get("system"), images=kw.get("images"))
    if not ok:
        return {"provider": provider_for(model), "model": model, "text": None, "in_tok": 0, "out_tok": 0,
                "latency": 0.0, "cost": None, "finish_reason": None, "truncated": None,
                "error": f"payload too large: {detail} — split it rather than letting the vendor clip it"}
    _explicit = max_tokens is not None
    _structured = kw.get("schema") is not None
    # An INTERNAL, deliberately-tiny call (a connectivity / resolver / effort-heal probe) is the ONE case that keeps its
    # own small max_tokens; every other caller's max_tokens is IGNORED (output_budget owns it — see below).
    _internal_tiny = bool(_probe or getattr(_resolve_guard, "on", False) or getattr(_heal_guard, "on", False))
    # sig NAMES the call-class for TELEMETRY + the ESTIMATE (keyed PER MODEL so Haiku never sizes Opus) + the guardrail-E
    # runaway norm — NOT for the budget, which is the model ceiling regardless. A caller may pass a raw INTENT (keyed
    # per-model here) OR an already-built 16-hex bulkgate.resolve_sig (used AS-IS, never double-keyed into a namespace no
    # registered estimate reads). No budget depends on sig any more, so a call without one is fine (it just isn't keyed).
    _is_sig = isinstance(sig, str) and len(sig) == 16 and all(c in "0123456789abcdef" for c in sig)
    _sig_key = (sig if _is_sig else bulkgate.resolve_sig(model, template_id=sig)) if sig else None
    _mx0 = (bulkgate.resolve_maxtokens(_sig_key, model=model) or {}) if _sig_key else {}   # guardrail-E pre-call runaway norm
    #        (before this call lands); pass `model` so a COLD class carries its reasoning-inclusive seed as the norm
    # THE OUTPUT BUDGET — the ONE home (output_budget; docs/CANONICAL_CONCERNS.json). The caller's max_tokens is IGNORED
    # for a normal call: spendguard owns the budget, which is the model's CEILING. max_output is billed on ACTUAL tokens,
    # so a high ceiling is free and the ONLY failure is one set too LOW (it truncates). The ceiling already covers a
    # structured JSON, a reasoning model's hidden tokens, and any prose length — so the old explicit / structured-floor /
    # reasoning-floor / clamp branches all collapse into this one call. An internal tiny probe keeps its deliberate value.
    if _explicit and not _internal_tiny:
        _warn_once_caller_maxtokens(sig or model, int(max_tokens))    # caller cap IGNORED — spendguard sets the ceiling
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    if (kw.get("schema") or _call_corpus_accessors.resolve_calls_current().get("bounded_structured")) and kw.get("reasoning") is None and not _internal_tiny and provider_for(model) != "anthropic":
        kw["reasoning"] = "minimal"  # bounded structured work uses the provider-normalized lowest effort
    max_tokens = output_budget(model, requested=max_tokens, internal_tiny=_internal_tiny,
                               bounded_structured=bool(kw.get("schema") or kw.get("contract")))
    _cap = output_budget(model)                     # the doubling ladder's upper bound == the ceiling; a truncation AT it
    #                                                 means the output genuinely exceeds the model max (the jumbo case)
    attempt, budget = 0, int(max_tokens)
    try:
        _win_vendor = provider_for(model)    # the vendor for the dynamic connection window; SAFE — an unregistered model
    except Exception:                        # (e.g. a test 'fake-model') has no provider, so window bookkeeping is skipped
        _win_vendor = None
    while True:
        r = call(model, prompt, max_tokens=budget, _no_guard=True, no_substitution=_no_sub, **kw)
        _executor = r.get("executor")
        _window_key = (f"lane:{_executor}" if _executor in (entry[0] for entry in _LANES.values())
                       else _win_vendor)
        if r.get("error") and r.get("error_type") != "CutOffReply":
            if _window_key and not r.get("_lane_window_recorded"):
                from spendguard.manage.token_operations import lane_recovery as _window_recovery
                if _window_recovery.provider_refusal_kind(r) == "load_testable_rate_limit":
                    from spendguard.manage.token_operations import dispatch as _dsp
                    _dsp.shrink_connection_window(_window_key, r)
            return {**r, "truncated": None}                   # an errored call was not truncated, it failed
        # A limit that was never sent cannot have cut the reply. Most plan routes have no output limit and only estimate
        # the reply size, so a plan route's reply is compared with the limit that route says it sent, or with none.
        _limit_sent = r.get("output_limit_sent") if _window_key == f"lane:{_executor}" else budget
        trunc = (r.get("error_type") == "CutOffReply" or
                 bulkgate.resolve_is_truncated(r.get("finish_reason"), r.get("out_tok"), _limit_sent))
        # REASONING MODELS SPEND THE BUDGET WHERE YOU CANNOT SEE IT. On gpt-5/o-series the hidden reasoning
        # tokens are billed against max_tokens, so a cap that looks generous — 4000 — can be consumed
        # entirely by reasoning, and what comes back is a well-formed response whose visible text is "".
        # Usually the API says finish_reason="length" and the check above catches it. It does not always:
        # the model can stop cleanly having emitted only reasoning, and then nothing above fires, because
        # nothing was truncated in the ordinary sense — the answer was simply never written.
        #
        # An empty visible answer from a call that GENERATED TOKENS is not an answer. Left alone it is the
        # worst version of this whole defect: "" parses as nothing, reads as "no findings", and carries no
        # error at all. Treated as a truncation so it takes the same doubling retry, which is also the right
        # remedy — more budget is exactly what a reasoning model needs to get past thinking and start writing.
        if not trunc and (r.get("out_tok") or 0) > 0 and not (r.get("text") or "").strip():
            trunc = True
            r = {**r, "empty_answer": True}
        # A PROBE uses a DELIBERATELY-tiny cap; recording its truncation poisons the class recommend (a probe whose
        # visible out_tok is 1 makes recommend = 1*2 = 2) and fires a misleading "hit max_tokens=64" warning. It is
        # not a measurement of the class's real output need → do not record it at all.
        if _sig_key and not _probe:
            try:
                # An EMPTY reasoning reply (out_tok>0, no visible text) is NOT a real short output — record it as
                # TRUNCATED so bulkgate.resolve_maxtokens CENSORS it (it measured a too-small cap, not the work). Recorded as a
                # genuine tiny output it would drag the learned recommend DOWN and the class would re-fire low forever;
                # censoring it lets the successful heal's large out_tok become the recommend the next call starts from.
                _fr = "length" if r.get("empty_answer") else r.get("finish_reason")
                bulkgate.resolve_note_response(_sig_key, model, r.get("out_tok"), max_tokens=_limit_sent,
                                       finish_reason=_fr)   # per-model key (see _sig_key above)
                # GUARDRAIL E — PER-CALL RUNAWAY BREAKER. out_tok many times the class's MEASURED p99 (norm read
                # PRE-call as _mx0, so the runaway can't inflate its own baseline) is a runaway the loose reasoning
                # ceiling never truncates — record it so it is VISIBLE (never aborted: a cut reasoning call still bills
                # for nothing; guardrail D's budget_usd cap bounds the $). No-op without a trustworthy norm.
                bulkgate.resolve_check_runaway(_sig_key, model, r.get("out_tok"), norm=_mx0)
            except Exception:
                pass                                          # telemetry must not break the call
        if not trunc:
            if _window_key:                    # ACK (a clean, non-truncated success) → AIMD-grow the connection
                from ... import dispatch as _dspg   # window toward the default (its own handler propagates a stop)
                _dspg.grow_connection_window(_window_key)
            return {**r, "truncated": False, "max_tokens_used": budget}
        attempt += 1
        _empty = bool(r.get("empty_answer"))
        # A REASONING-EMPTY is not "the answer was too long" — the model spent the whole cap THINKING and never began
        # to write. Returning text=None hands the caller nothing and the task re-fires forever; the only remedy is
        # MORE room. So an empty JUMPS to the reasoning floor and is NOT abandoned when `retries` (which bounds
        # long-answer doublings) is spent — only the model's own output ceiling stops it. Ordinary truncation keeps
        # the `retries` bound. A probe never grows (it is one deliberate tiny shot). Crucially, the heal that finally
        # succeeds records a NON-truncated out_tok via note_response above, so bulkgate.resolve_maxtokens LEARNS the real need
        # → the next call of this class STARTS high enough and never empties again (this is what ends the every-run re-fire).
        _can_grow = (not _adapter_provider_already_admitted() and budget < int(_cap)
                     and not _probe and (_empty or attempt <= retries))
        if not _can_grow:
            import sys as _sys
            _why = "empty (reasoning consumed the budget)" if _empty else "truncated"
            _sys.stderr.write(f"[spendguard] reply STILL {_why} at {budget} tokens after {attempt} attempt(s) — "
                              f"returning text=None so it cannot be read as a short answer.\n")
            _terr = f"{_why} at {budget} tokens"
            if _structured:
                _terr = (f"STRUCTURED (JSON) reply {_terr} — the object is INCOMPLETE, not empty; a caller must read "
                         f"this as 'truncated, retry larger', NEVER as 'no findings'")
            # finish_reason='length' + truncated=True make this a TYPED truncation (vendor_call classifies it TRUNCATED,
            # whose .text RAISES) so a cut structured body can never be read as a short/empty answer.
            return {**r, "text": None, "truncated": True, "max_tokens_used": budget,
                    "finish_reason": (r.get("finish_reason") or "length"), "error": _terr}
        budget = min(max(budget * 2, TOKEN_FLOOR if _empty else 0), int(_cap))


# `call` now does everything this did. Kept as an alias so the callers wired to it this morning keep working
# and so nothing reads as if there were two ways to make a call — there is one.
call_complete = call


from . import execution_accessors as _execution_accessors

_execution_accessors.set__LANES_resolver(lambda: _LANES)
_execution_accessors.set__compose_gemini_reasoning_resolver(lambda *a, **k: _compose_gemini_reasoning(*a, **k))
_execution_accessors.set__est_call_tokens_resolver(lambda *a, **k: _est_call_tokens(*a, **k))
_execution_accessors.set__exception_failure_kind_resolver(lambda *a, **k: _exception_failure_kind(*a, **k))
_execution_accessors.set__executor_resolver(lambda *a, **k: _executor(*a, **k))
_execution_accessors.set__image_input_tokens_resolver(lambda *a, **k: _image_input_tokens(*a, **k))
_execution_accessors.set__lane_cooling_resolver(lambda *a, **k: _lane_cooling(*a, **k))
_execution_accessors.set__lane_for_resolver(lambda *a, **k: _lane_for(*a, **k))
_execution_accessors.set_output_budget_resolver(lambda *a, **k: output_budget(*a, **k))
_execution_accessors.set_json_schema_request_resolver(lambda *a, **k: json_schema_request(*a, **k))
_execution_accessors.set__warn_once_caller_maxtokens_resolver(lambda *a, **k: _warn_once_caller_maxtokens(*a, **k))
_execution_accessors.set__heal_guard_resolver(lambda: _heal_guard)
_execution_accessors.set__resolve_guard_resolver(lambda: _resolve_guard)
_execution_accessors.set__lane_model_cooling_resolver(lambda *a, **k: _lane_model_cooling(*a, **k))
_execution_accessors.set__load_image_resolver(lambda *a, **k: _load_image(*a, **k))
_execution_accessors.set_call_resolver(lambda *a, **k: call(*a, **k))
_execution_accessors.set_deadline_for_resolver(lambda *a, **k: deadline_for(*a, **k))
_execution_accessors.set_llm_capability_import_names_resolver(lambda *a, **k: llm_capability_import_names(*a, **k))
_execution_accessors.set_metered_fallback_id_resolver(lambda *a, **k: metered_fallback_id(*a, **k))
_execution_accessors.set_provider_for_resolver(lambda *a, **k: provider_for(*a, **k))
_execution_accessors.set__oai_compat_client_resolver(lambda: _oai_compat_client)
_execution_accessors.set_schema_capability_resolver(lambda *a, **k: schema_capability(*a, **k))
_execution_accessors.set_strict_map_violation_resolver(lambda *a, **k: strict_map_violation(*a, **k))
_execution_accessors.set_structured_reply_resolver(lambda *a, **k: structured_reply(*a, **k))
_execution_accessors.set_vision_resolver(lambda *a, **k: vision(*a, **k))

from .embeddings import (  # noqa: E402,F401
    EMBED_CHECKPOINT_DIRNAME,
    EMBED_CHECKPOINT_INFLIGHT_GRACE_HOURS,
    EMBED_CHECKPOINT_INFLIGHT_GRACE_SECONDS,
    EMBED_CHECKPOINT_SECONDS_PER_HOUR,
    _embed_checkpoint_dir,
    _embed_checkpoint_path,
    _embed_default_model,
    embed,
    embed_batch,
    embed_compare,
    gc_embed_checkpoints,
    migrate_cold_legacy_embed_checkpoints,
)


# Three sequential identity probes each have this timeout; allow additional time for the SQLite write.
CONSUMER_REGISTRATION_GIT_PROBE_COUNT = 3
CONSUMER_REGISTRATION_WRITE_ALLOWANCE_SECONDS = 5
CONSUMER_REGISTRATION_EXIT_WAIT_SECONDS = (
    config.GIT_PROBE_TIMEOUT_SECONDS * CONSUMER_REGISTRATION_GIT_PROBE_COUNT
    + CONSUMER_REGISTRATION_WRITE_ALLOWANCE_SECONDS
)
_consumer_registration_start_lock = threading.Lock()
_consumer_registration_started_pid = None
_consumer_registration_workers = []
_consumer_registration_exit_hook_registered = False
_consumer_registration_exit_stopped = False


def _wait_for_consumer_registration_at_exit(deadline=None):
    """Bound shutdown even if a probe or registry operation becomes stuck."""
    global _consumer_registration_exit_stopped
    _consumer_registration_exit_stopped = True
    wait_deadline = time.monotonic() + CONSUMER_REGISTRATION_EXIT_WAIT_SECONDS
    if deadline is not None:
        wait_deadline = min(wait_deadline, deadline)   # never outspend the shared exit grace
    for worker in _consumer_registration_workers:
        worker.join(max(0, wait_deadline - time.monotonic()))
    from spendguard.platform import platform_accessors
    if any(worker.is_alive() for worker in _consumer_registration_workers) or (
        _consumer_registration_workers and not platform_accessors.resolve_consumer_registered_here()
    ):
        print("spendguard: consumer registration abandoned at exit", file=sys.stderr)


def _finish_consumer_registration():
    """Register in the worker and allow a later call to retry an unsuccessful insert."""
    global _consumer_registration_started_pid
    from spendguard.platform import platform_accessors
    try:
        platform_accessors.resolve_register_consumer()
    finally:
        if not platform_accessors.resolve_consumer_registered_here():
            with _consumer_registration_start_lock:
                _consumer_registration_started_pid = None


def _start_consumer_registration():
    """Start fleet bookkeeping once per process without charging request latency."""
    global _consumer_registration_started_pid, _consumer_registration_exit_hook_registered
    global _consumer_registration_exit_stopped
    pid = os.getpid()
    if _consumer_registration_started_pid == pid:
        return
    with _consumer_registration_start_lock:
        if _consumer_registration_started_pid == pid:
            return
        if _consumer_registration_exit_stopped:
            # After the exit stop ran, a late start would be a worker nobody still joins;
            # the row is skipped and a fleet liveness pass reaps any stale identity.
            config.warn_once("spendguard: consumer registration refused after the package exit stop")
            return
        if not _consumer_registration_exit_hook_registered:
            from spendguard.store.configuration import EXIT_PHASE_WAITERS, register_configured_package_exit_stop
            if not register_configured_package_exit_stop(
                    "consumer_registration_wait", EXIT_PHASE_WAITERS,
                    _wait_for_consumer_registration_at_exit):
                _consumer_registration_exit_stopped = True
                config.warn_once("spendguard: consumer registration refused after the package exit stop")
                return
            _consumer_registration_exit_hook_registered = True
        # Daemon status lets the bounded exit hook abandon a stuck worker without blocking shutdown.
        worker = threading.Thread(target=_finish_consumer_registration, daemon=True)
        _consumer_registration_started_pid = pid
        try:
            worker.start()
            _consumer_registration_workers.append(worker)
        except Exception:
            _consumer_registration_started_pid = None
            raise


def _reset_consumer_registration_after_fork():
    global _consumer_registration_start_lock, _consumer_registration_started_pid, _consumer_registration_workers
    global _consumer_registration_exit_hook_registered, _consumer_registration_exit_stopped
    _consumer_registration_start_lock = threading.Lock()
    _consumer_registration_started_pid = None
    _consumer_registration_workers = []
    _consumer_registration_exit_hook_registered = False   # the forked child registers its own wait
    _consumer_registration_exit_stopped = False


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_consumer_registration_after_fork)


def expire_judge_lane_marks(lane):
    from ... import lane_servability
    return lane_servability.expire_lane_unserved_marks(lane)


_execution_accessors.set_expire_judge_lane_marks_resolver(expire_judge_lane_marks)

_execution_accessors.set_safe_input_chars_resolver(safe_input_chars)
