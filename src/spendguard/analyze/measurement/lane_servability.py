"""MEASURED lane↔model servability — which models a subscription LANE actually serves right now, learned from the
ledger's own outcomes, and a SHIFT detector that fires loud when a model a lane used to serve stops serving.

Why this exists (measured 2026-10-06): codex-cli 0.160.1 dropped `gpt-5.6-sol` from the ChatGPT plan while the
METERED OpenAI API kept listing it. A `/models` cross-check alone could NOT catch that — the metered endpoint has no
view of what a *plan* serves. So the authoritative signal for a lane/plan drop is the lane's OWN measured outcomes
(_call_corpus_accessors.resolve_calls_lane_model_outcomes): a (lane, model) that was succeeding and flips to a wall of transport_errors with ZERO
successes is a drop, established by the PATTERN, never by parsing an error string (agentic-decisions doctrine: this is
measurement, not prose). On a detected shift this module ALSO re-pulls the provider's live /models ($0) to tell a
lane/plan drop (id still metered-listed) from a provider-wide drop (id gone) from a rename (a near-match appeared),
writes the result into the catalog's lane_models/lane_unserved namespaces, and raises LOUD.

Nothing here decides meaning with regex; thresholds are counts over MEASURED outcomes and are config-overridable, never
hardcoded. $0 (ledger reads + a free /models GET). Never raises on the hot path — a servability read must not break
routing."""
from spendguard.generate.execution import execution_accessors as _execution_accessors
import os
import sys

from ... import config

# Policy thresholds — DEFAULTS here, each overridable via config [lane_servability] or the matching env var, so a
# different estate tunes them without editing source (no-hardcode rule). They are counts over MEASURED outcomes.
_WINDOW_HOURS_DEFAULT = 48        # the "recent" window the served/rejected verdict is measured over
_MIN_FAIL_DEFAULT = 12            # recent failures with zero recent successes before a model is called rejected
_MIN_PRIOR_OK_DEFAULT = 50        # all-time successes that make a fresh wall of failures a SHIFT (vs never-worked)
_SHIFT_FAIL_DEFAULT = 20          # recent failures that trip the LOUD shift alert + /models re-pull (the operator's 10–20)
_OK_RATE_MIN_TOTAL_DEFAULT = 20   # recent attempts required before a success RATE is trusted (evidence sufficiency, not a quality bound)
_STRUCTURED_REJECTION_CONFIRMATIONS = 1  # A provider's structured model-unavailable signal is definitive.


def _int_cfg(key, default, env):
    """A single integer policy knob: env var wins, then config [lane_servability].<key>, then the default. Any
    unparseable value falls back to the default rather than raising on the routing path."""
    try:
        v = os.environ.get(env)
        if v is None:
            v = config._cfg_get("lane_servability", key, None)
        return int(v) if v is not None else int(default)
    except (TypeError, ValueError):
        return int(default)


def _opt_float_cfg(key, env):
    """An OPTIONAL float policy knob — env var wins, then config [lane_servability].<key>, else None. Returns None
    when the operator has set no value: there is deliberately NO baked-in default, because this knob is a quality
    bound (what success rate is 'acceptable') that only the operator should pick — code must not hand-pick it."""
    try:
        v = os.environ.get(env)
        if v is None:
            v = config._cfg_get("lane_servability", key, None)
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _window_hours():
    return _int_cfg("window_hours", _WINDOW_HOURS_DEFAULT, "SPENDGUARD_LANE_SERVABILITY_WINDOW_HOURS")


def lane_readiness(lane):
    """Readiness from MEASURED recent outcomes, NOT just auth/binary presence — defect 2 (codex printed '🟢 ready'
    while failing 4 of 5 calls, because the probe only checked that a binary + token existed). Returns
    {"ok_rate": float|None, "ok": int, "total": int, "rejected": [...], "shifted": [...], "degraded": bool}.
    ok_rate is None when there is no recent evidence (never read as 'bad'). `rejected`/`shifted` name the SPECIFIC
    dropped models (a zero-recent-success + sustained-failure PATTERN — measurement, not a hand-picked bound), so a
    surface says WHICH model died rather than condemning a lane that still serves its others (codex still serves luna
    + gpt-6-sol). `degraded` is a broad-failure flag that trips ONLY when the operator has explicitly CONFIGURED a
    success-rate floor ([lane_servability].ok_rate_floor) and it is breached with enough attempts to trust — there is
    no code-chosen cutoff, because 'what rate is acceptable' is the operator's judgement. $0 ledger read; never raises."""
    obs = observed_lane_models(lane)
    ok = sum(int(d.get("recent_ok", 0)) for d in obs.get("detail", {}).values())
    fail = sum(int(d.get("recent_fail", 0)) for d in obs.get("detail", {}).values())
    total = ok + fail
    rate = (ok / total) if total else None
    floor = _opt_float_cfg("ok_rate_floor", "SPENDGUARD_LANE_SERVABILITY_OK_RATE_FLOOR")
    min_total = _int_cfg("ok_rate_min_total", _OK_RATE_MIN_TOTAL_DEFAULT, "SPENDGUARD_LANE_SERVABILITY_OK_RATE_MIN_TOTAL")
    degraded = bool(floor is not None and rate is not None and total >= min_total and rate < floor)
    return {"ok_rate": rate, "ok": ok, "total": total,
            "rejected": obs.get("rejected", []), "shifted": obs.get("shifted", []), "degraded": degraded}


def _since_iso(hours):
    import datetime as _dt
    return (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=int(hours))).isoformat()


def _servability_provider_lanes():
    """The configured subscription lanes and each one's metered PROVIDER (for a /models cross-check), derived from
    _execution_accessors.resolve__LANES() ({provider: (lane, model)}) — never a hardcoded list."""
    try:
        return {lane: prov for prov, (lane, _m) in _execution_accessors.resolve__LANES().items()}
    except Exception:
        return {}


def observed_lane_models(lane, window_hours=None, *, explicit_subscription=False):
    """The MEASURED verdict for one lane: {"served": [...], "rejected": [...], "shifted": [...], "asof": iso,
    "detail": {model: {...}}}. A model is SERVED if it has ≥1 success in the recent window; REJECTED if it has zero
    recent successes and ≥min_fail recent failures; SHIFTED (a subset of rejected, the loud case) if it ALSO has
    ≥min_prior_ok successes across all history — i.e. it used to work and stopped. Pure read; writes nothing. {}-ish
    default with status unavailable and error class on a read error; governance stops propagate."""
    out = {"served": [], "rejected": [], "shifted": [], "asof": None, "detail": {}, "status": "measured"}
    if not lane:
        return out
    try:
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
        wh = int(window_hours if window_hours is not None else _window_hours())
        min_fail = _int_cfg("min_fail", _MIN_FAIL_DEFAULT, "SPENDGUARD_LANE_SERVABILITY_MIN_FAIL")
        min_prior_ok = _int_cfg("min_prior_ok", _MIN_PRIOR_OK_DEFAULT, "SPENDGUARD_LANE_SERVABILITY_MIN_PRIOR_OK")
        options = {"explicit_subscription": True, "strict": True} if explicit_subscription else {}
        recent = _call_corpus_accessors.resolve_calls_lane_model_outcomes(lane, since=_since_iso(wh), **options)
        alltime = _call_corpus_accessors.resolve_calls_lane_model_outcomes(lane, since=None, **options)
        import datetime as _dt
        out["asof"] = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
        for model in sorted(set(recent) | set(alltime)):
            r = recent.get(model, {"ok": 0, "fail": 0})
            a = alltime.get(model, {"ok": 0, "fail": 0})
            rec = {"recent_ok": r.get("ok", 0), "recent_fail": r.get("fail", 0),
                   "total_ok": a.get("ok", 0), "total_fail": a.get("fail", 0),
                   "last_ok": r.get("last_ok") or a.get("last_ok"),
                   "last_fail": r.get("last_fail") or a.get("last_fail")}
            out["detail"][model] = rec
            if rec["recent_ok"] > 0:
                out["served"].append(model)
            elif rec["recent_fail"] >= min_fail:
                out["rejected"].append(model)
                if rec["total_ok"] >= min_prior_ok:
                    rec["shift"] = True
                    out["shifted"].append(model)
            # else: too little evidence either way — neither served nor rejected (never a guess)
    except Exception as exc:
        from spendguard.analyze.cost_estimation import stop_or_locked
        if stop_or_locked(exc):
            raise
        out = {"served": [], "rejected": [], "shifted": [], "asof": None, "detail": {},
               "status": "unavailable", "error_class": type(exc).__name__}
    return out


def _served_provider_model_ids(provider):
    """The provider's live METERED /models ids right now — a free GET via the catalog's own fetch primitive. None on
    any failure (cannot-check, never read as 'gone')."""
    try:
        res = _execution_accessors.resolve_list_models(provider)
        if res.get("error"):
            return None
        return sorted({m.get("id") for m in (res.get("models") or []) if m.get("id")})
    except Exception:
        return None


def _classify_drop(provider, model, metered_ids):
    from ._lane_servability_evidence import classify_servability_drop
    return classify_servability_drop(provider, model, metered_ids, _execution_accessors)


def detect_served_shift(lane, announce=True):
    """Detect models this lane USED TO serve that have shifted to a wall of transport errors, and for each: re-pull the
    provider's live /models ($0) to classify the drop (lane/plan vs provider-wide vs rename), raise LOUD, and return a
    record. The loud-raise trigger is ≥shift_fail recent failures (the operator's 10–20). Returns [] when nothing
    shifted. Does NOT itself swap a model — resolution is lane_served_substitute's job on the next dispatch; this names
    the problem and feeds the catalog so that resolution has ground to stand on."""
    shifts = []
    try:
        shift_fail = _int_cfg("shift_fail", _SHIFT_FAIL_DEFAULT, "SPENDGUARD_LANE_SERVABILITY_SHIFT_FAIL")
        obs = observed_lane_models(lane)
        provider = _servability_provider_lanes().get(lane)
        metered = None
        for model in obs.get("shifted", []):
            rec = obs["detail"].get(model, {})
            if rec.get("recent_fail", 0) < shift_fail:
                continue                                   # a real shift but below the loud-alert floor — recorded by refresh, not shouted
            if metered is None and provider:
                metered = _served_provider_model_ids(provider)   # pull once per lane, only when a loud shift is present
            why = _classify_drop(provider, model, metered)
            shift = {"lane": lane, "model": model, "provider": provider,
                     "recent_fail": rec.get("recent_fail", 0), "total_ok": rec.get("total_ok", 0), **why}
            shifts.append(shift)
            if announce:
                _announce_shift(shift)
    except Exception:
        pass
    return shifts


def _announce_shift(shift):
    """Raise a shift LOUD — a persistent reliability alert (rides the receipt banner) plus a one-line stderr notice
    with the actionable diagnosis. Never raises."""
    lane, model = shift.get("lane"), shift.get("model")
    kind, repl = shift.get("kind"), shift.get("replacement")
    if kind == "lane-drop":
        diag = (f"the {lane} plan dropped {model!r} (still on the metered API) — route this lane's work to a served "
                f"model (`spendguard lanes set-model {lane} <tier> <served-id>`)")
    elif kind == "provider-drop":
        diag = f"{model!r} is gone from the provider entirely — pick a current model"
    elif kind == "rename":
        diag = f"{model!r} looks renamed to {repl!r} — update the config / lane_models to the new id"
    else:
        diag = f"{model!r} stopped serving on {lane}; the /models cross-check could not run (check the key/network)"
    msg = (f"lane {lane}: {shift.get('recent_fail')} recent transport failures on {model!r} after "
           f"{shift.get('total_ok')} prior successes — {diag}")
    try:
        from . import reliability
        reliability.note_lane_model_shift(lane, model, msg)
    except Exception:
        pass
    print(f"[spendguard] ⚠ LANE SERVABILITY SHIFT — {msg}", file=sys.stderr)


def lane_served_substitute(lane, requested):
    """(served_id, reason) — resolve a model the LANE is MEASURED to no longer serve to one it DOES serve, or
    (requested, None) when `requested` is not lane-rejected (nothing to do) or no served replacement exists.

    The lane-aware sibling of vendor_call.served_substitute: THAT one resolves against the vendor's metered∪lane
    UNION, so it leaves gpt-5.6-sol alone (the metered OpenAI API still serves it) and never sees the plan drop;
    THIS keys on the LANE's own measured reject/serve sets, the only place a plan drop is visible. The pick is
    DETERMINISTIC and $0 — the operator's own declared lane models (advisor.lane_models per tier), filtered to ones
    the lane is measured to still serve, STRONG first so a dropped model's replacement never silently DOWNGRADES
    capability; then any other served id as a last resort. No LLM call and no error-prose parsing. A lane
    substitution is a DIFFERENT model, so the caller must NOT apply it under no_substitution (measurement) — that
    gate is the caller's; this function is only ever invoked on the non-pinned path."""
    if not lane or not requested:
        return requested, None
    try:
        from ...store.reference_data import reference_data_accessors
        rejected = set(reference_data_accessors.resolve_lane_unserved_ids(lane) or [])
        if requested not in rejected:
            return requested, None                        # not known-dead on this lane → nothing to resolve
        served = set(reference_data_accessors.resolve_lane_model_ids(lane) or [])
        candidates = []
        for tier in ("strong", "cheap"):                  # operator intent, strong-first (no capability downgrade)
            m = reference_data_accessors.resolve_lane_model_for_tier(lane, tier)
            if m and m in served and m not in rejected and m not in candidates:
                candidates.append(m)
        for m in sorted(served - rejected):               # last resort: any other measured-served id
            if m not in candidates:
                candidates.append(m)
        if not candidates:
            return requested, None                        # nothing served to fall to → honest metered path upstream
        pick = candidates[0]
        return pick, f"{lane} no longer serves {requested} → its served model {pick}"
    except Exception:
        return requested, None


_REFRESH_THROTTLE_S_DEFAULT = 600          # process-local: at most one failure-triggered refresh per lane per window
_last_refresh = {}                         # lane -> monotonic ts of the last failure-triggered refresh


def maybe_refresh_on_failure(lane):
    """Throttled trigger for the dispatch FAILURE path: when a lane call misses, re-measure that lane's servability
    (cheap ledger read; the /models re-pull fires only if a real shift is present) so a NEW plan drop is recorded and
    shouted within one throttle window instead of bleeding to metered all day. Process-local throttle (the ledger it
    reads is shared, so one refresh per process per window is enough). $0 on the common path. Never raises — it rides
    the error path and must not turn a recoverable miss into a crash."""
    if not lane:
        return
    try:
        import time as _t
        interval = _int_cfg("refresh_throttle_s", _REFRESH_THROTTLE_S_DEFAULT, "SPENDGUARD_LANE_SERVABILITY_REFRESH_S")
        now = _t.monotonic()
        last = _last_refresh.get(lane)
        if last is not None and (now - last) < interval:
            return
        _last_refresh[lane] = now
        refresh_lane_servability(lane)
    except Exception:
        pass


_PROBE_PROMPT = "reply with the single word: ok"       # a tiny $0 recovery probe — content is irrelevant, only ok-vs-error
_PROBE_TIMEOUT_S = 60                                   # a lane recovery probe is bounded; a hung probe must not wedge


def _resolve_servability_lane_module(lane):
    """The executor module for a lane (codex → codex_exec, …), from _execution_accessors.resolve__LANES() — never a hardcoded map. None if
    the lane is unknown or its module cannot be imported."""
    try:
        import importlib
        for _prov, (ln, mod) in _execution_accessors.resolve__LANES().items():
            if ln == lane:
                return importlib.import_module(f"...{mod}", __package__)
    except Exception:
        return None
    return None


def finalize_reprobe_recovery(lane, rejected, recorded_success, out):
    """Finish a recovery after the successful probes have durable call rows.

    Keep the catalog mark if the audited transition fails. The caller can report
    the observed success separately, while admission still treats the model as
    unserved until the background owner can complete the transition.

    The catalog transition handles the successful set together, because its
    served and rejected lists must remain complementary. Alert clearing runs
    afterward and is reported per model; a broken alert cannot roll back a
    committed catalog recovery.

    A caller may inspect recovered for safe routing, observed_success for a
    vendor-health signal, and maintenance_gaps for the repair queue. These
    fields deliberately retain different facts from the same probe cycle.
    The call rows are written before any mark is cleared, keeping the
    observable order aligned with the stored admission decision.
    No maintenance exception escapes this finalization step after the vendor
    has already answered the probe.
    This keeps recovery reporting independent of a broken catalog or alert
    writer, while the persistent mark stays conservative.
    A future maintenance pass can retry that durable transition.
    The current response still carries the original vendor observation.
    Neither outcome is inferred from the other.
    """
    from . import reliability
    from ...store.reference_data import reference_data_accessors

    if not recorded_success:
        return
    # Every recorded success is offered in one catalog transaction. A failed
    # transaction leaves those models marked and reports one shared gap.
    try:
        served = list(reference_data_accessors.resolve_lane_model_ids(lane) or [])
        remaining = sorted(set(rejected) - set(recorded_success))
        audit_merge_lane_marks(lane, served + recorded_success, remaining)
    except Exception as exc:
        out["maintenance_gaps"].append({"step": "clear_marks", "error_class": type(exc).__name__})
        out["still"].extend(recorded_success)
        return
    out["recovered"] = recorded_success
    # Banner clearing is secondary to the catalog transition. Its failure is
    # visible but does not undo a recovery already committed to the catalog.
    for model in recorded_success:
        try:
            reliability.note_lane_model_ok(lane, model)
        except Exception as exc:
            out["maintenance_gaps"].append({"model": model, "step": "clear_alert",
                                            "error_class": type(exc).__name__})


def reprobe_rejected(lane):
    """RECOVERY probe: for each model this lane is MEASURED unserved (catalog.lane_unserved_ids), send ONE $0 lane call
    to test whether it serves AGAIN. This is the self-heal a transient outage needs — once a drop is recorded, the
    dispatch preflight auto-redirects that model, so no organic gated call ever re-tests it (gpt-5.6-sol hit exactly
    this: a sustained-but-transient outage recorded as a drop on 2026-10-06, then recovered). A successful probe moves
    the model served→out of the unserved set and clears its shift banner; a still-failing probe (a genuine
    deterministic 400, or a continuing outage) leaves it rejected, to be re-probed next time. Returns
    {"recovered", "still", "probed", "observed_success", "maintenance_gaps"}. A successful
    reply remains visible when its evidence or mark maintenance fails, without claiming recovery."""
    from ...store.reference_data import reference_data_accessors
    from spendguard.store.call_corpus import call_corpus_accessors as corpus

    out = {"recovered": [], "still": [], "probed": 0,
           "observed_success": [], "maintenance_gaps": []}
    # These lists represent different stages of the probe lifecycle:
    # observed_success records what the lane actually returned;
    # recorded_success contains replies with a durable call row;
    # recovered contains only models whose catalog mark was cleared.
    # Each later stage is a subset of the preceding one, so consumers can
    # distinguish a working lane from incomplete evidence maintenance.
    recorded_success = []
    # Resolve the rejected snapshot once for this run. New marks appearing
    # during a probe are protected by the catalog's audited merge semantics.
    # The snapshot defines the exact models attempted in this cycle.
    rejected = list(reference_data_accessors.resolve_lane_unserved_ids(lane) or [])
    if not rejected:
        return out
    # A missing executor is an untestable lane, not evidence of recovery.
    # Preserve the durable marks so dispatch continues to avoid those pairs.
    mod = _resolve_servability_lane_module(lane)
    if mod is None or not hasattr(mod, "run_prompt"):
        return out
    provider = _servability_provider_lanes().get(lane)
    for model in rejected:
        out["probed"] += 1
        try:
            import time
            import spendguard.manage.token_operations as lane_dispatch
            started = time.monotonic()
            lane_dispatch.resolve_acquire_explicit_lane(lane, _PROBE_TIMEOUT_S)
            try:
                remaining = _PROBE_TIMEOUT_S - (time.monotonic() - started)
                if remaining <= 0:
                    raise TimeoutError("lane reprobe admission exhausted its deadline")
                result = mod.run_prompt(_PROBE_PROMPT, model=model, timeout=remaining)
            finally:
                lane_dispatch.resolve_release_explicit_lane(lane)
        except Exception:
            # Admission or transport can fail independently for each model.
            # An unfinished attempt never prevents the next probe.
            out["still"].append(model)
            continue
        if not result.get("text") or result.get("error"):
            # The probe itself supplied no usable success evidence. This model
            # remains marked and can be tried again by a later maintenance run.
            out["still"].append(model)
            continue
        # Record the successful probe before clearing the durable mark.
        # A lost call row cannot be used to claim audited recovery. Continue
        # probing the remaining models even if this model's write fails.
        out["observed_success"].append(model)
        try:
            corpus.resolve_calls_record_call(provider=provider, model=model, kind="subscription", cost=0.0,
                                             in_tok=int(result.get("in_tok") or 0), out_tok=result.get("out_tok"),
                                             latency=result.get("latency"), intent="spendguard:lane-reprobe",
                                             executor=lane, outcome="ok", served_call_row=False)
        except Exception as exc:
            # A failed row write leaves admission conservative for this model.
            # The remote success remains in the result for diagnostics, while
            # the next model still gets its own independent probe attempt.
            out["maintenance_gaps"].append({"model": model, "step": "record_success",
                                            "error_class": type(exc).__name__})
            out["still"].append(model)
            continue
        recorded_success.append(model)
    finalize_reprobe_recovery(lane, rejected, recorded_success, out)
    # The result preserves observed and committed stages independently, so a
    # maintenance gap never turns a successful probe into a false failure.
    return out


def refresh_lane_servability(lane=None, announce=True, reprobe=False):
    """Observe every configured lane (or one), write its served/rejected sets into the catalog, and fire the loud
    shift detector. The $0 entry point a periodic refresh or a transport-error burst calls. With reprobe=True it also
    RECOVERY-probes each lane's rejected models (a $0 lane call apiece) so a model that came back self-heals — OFF by
    default so the hot failure-trigger path stays cheap; a periodic/manual refresh turns it on. Returns
    {lane: {"served", "rejected", "shifted", "shifts", "recovered"}}. Never raises."""
    out = {}
    try:
        from ...store.reference_data import reference_data_accessors
        lanes = [lane] if lane else list(_servability_provider_lanes().keys())
        for ln in lanes:
            obs = observed_lane_models(ln)
            if obs["served"] or obs["rejected"]:
                existing = set(reference_data_accessors.resolve_lane_unserved_ids(ln) or [])
                # Generic failures remain useful diagnostics, but only provider-structured
                # rejection is sufficient to create a durable admission mark.
                from spendguard.store.call_corpus import call_corpus_accessors as corpus
                recent = corpus.resolve_calls_lane_model_outcomes(ln, since=_since_iso(_window_hours()))
                confirmed = {model for model in obs["rejected"]
                             if recent.get(model, {}).get("by_outcome", {}).get("structured_model_unavailable", 0)
                             >= _STRUCTURED_REJECTION_CONFIRMATIONS}
                rejected = sorted((existing | confirmed) - set(obs["served"]))
                audit_merge_lane_marks(ln, obs["served"], rejected, asof=obs["asof"])
            shifts = detect_served_shift(ln, announce=announce) if obs["shifted"] else []
            recovered = reprobe_rejected(ln)["recovered"] if reprobe else []
            out[ln] = {"served": obs["served"], "rejected": obs["rejected"],
                       "shifted": obs["shifted"], "shifts": shifts, "recovered": recovered}
    except Exception:
        if reprobe:
            raise
    return out


def record_structured_lane_rejection(lane, model, result):
    """Persist a deterministic provider-declared model rejection for admission preflight."""
    if (not lane or not model or not isinstance(result, dict)
            or result.get("error_code") not in _execution_accessors.UNSERVABLE_MODEL_ERROR_CODES):
        return False
    return persist_structured_lane_rejection(lane, model, result, _servability_provider_lanes(), _window_hours(),
                                              _STRUCTURED_REJECTION_CONFIRMATIONS,
                                              _since_iso(_window_hours()))


def persist_structured_lane_rejection(lane, model, result, providers, window_hours, minimum, since):
    """Record structured evidence and mark only after the configured confirmation count."""
    from .reliability import persist_lane_rejection_evidence
    return persist_lane_rejection_evidence(lane, model, result, providers, minimum, since, audit_merge_lane_marks)


_LANE_MARK_TTL_HOURS_DEFAULT = 48


def unlisted_servability_mark_models(lane, models):
    """Read current listing evidence through the servability module's established dependencies.

    Admission and read-only route reports both use this evidence. The evidence reader
    receives accessors rather than importing them across domain boundaries.
    """
    from ._lane_servability_evidence import mark_models_missing_from_listing
    from ...store.reference_data import reference_data_accessors
    return mark_models_missing_from_listing(lane, models, reference_data_accessors, _execution_accessors)


def expire_lane_unserved_marks(lane):
    """Audit expiry unless a fresh listing still omits the marked model's call identity.

    A current omission supplies rejection evidence regardless of the original mark's age.
    Unknown listings retain the timestamp TTL rule; unknown timestamps remain marked.
    """
    from ._lane_servability_evidence import expire_servability_marks
    return expire_servability_marks(lane, _int_cfg, _servability_provider_lanes, _LANE_MARK_TTL_HOURS_DEFAULT,
                                    unlisted_servability_mark_models)


def audit_merge_lane_marks(lane, served, rejected, asof=None, *, basis=None, listing_ids=None):
    """Write one ledger record for each state transition before merging catalog sets."""
    from ._lane_servability_evidence import merge_servability_marks_with_audit
    return merge_servability_marks_with_audit(lane, served, rejected, _servability_provider_lanes,
                                               asof=asof, basis=basis, listing_ids=listing_ids)

# ── HOW MUCH TEXT A LANE CARRIES WHOLE ──────────────────────────────────────────────────────────────────────────
CARRIED_SIZE_INTENT = "spendguard:lane-carried-size"
CARRIED_SIZE_CODE_BYTES = 8                # random bytes per planted code; 16 hexadecimal characters in the text
CARRIED_SIZE_QUESTION = ("The text below holds {count} lines of the form 'CODE <16 characters>'. "
                         "Reply with every code you can see, in order, one per line, and nothing else.\n")


def _carried_size_probe_text(prompt_bytes, planted_codes):
    """(text of exactly `prompt_bytes`, the codes, the byte offset where each code ends): codes spread evenly."""
    import secrets
    if planted_codes < 1:
        raise ValueError("planted_codes must be at least 1")
    question = CARRIED_SIZE_QUESTION.format(count=planted_codes)
    codes = []
    while len(codes) < planted_codes:
        code = secrets.token_hex(CARRIED_SIZE_CODE_BYTES)
        if code not in codes:
            codes.append(code)
    body_bytes = prompt_bytes - 2 * len(question)       # asked before and after: a cut at either end leaves one
    code_line_bytes = len(f"\nCODE {codes[0]}\n")
    if body_bytes // planted_codes < code_line_bytes:
        raise ValueError(f"prompt_bytes={prompt_bytes} is too small for {planted_codes} codes: at least "
                         f"{2 * len(question) + planted_codes * code_line_bytes} bytes are needed")
    text, ends, line_number = question, [], 0
    for index, code in enumerate(codes):
        segment_end = len(question) + body_bytes * (index + 1) // planted_codes
        lines, size, filler_bytes = [], 0, segment_end - code_line_bytes - len(text)
        while size < filler_bytes:
            lines.append(f"Line {line_number}: the committee reviewed the quarterly plan.\n")
            size += len(lines[-1])
            line_number += 1
        text += "".join(lines)[:filler_bytes] + f"\nCODE {code}\n"
        ends.append(len(text) - 1)
    return text + question, codes, ends


def _estimated_plan_price(lane, model, provider, tokens):
    """(plan price in dollars or None, API price equivalent or None, what the plan price rests on)."""
    from spendguard.analyze.treasury import lane_plan_economics
    from spendguard.store.reference_data import realtime_cost
    try:
        api_equivalent = float(realtime_cost(model, tokens, 0, provider=provider))
    except (KeyError, TypeError, ValueError):
        api_equivalent = None
    row = next((row for row in lane_plan_economics() if row.get("lane") == lane and row.get("converged")), None)
    rate = ((row or {}).get("binding") or {}).get("eff_usd_per_tok")
    if rate is None:
        return None, api_equivalent, "unknown: this lane's plan allowance has not been measured yet"
    return float(rate) * tokens, api_equivalent, "monthly plan fee divided by the lane's measured allowance"


def _carried_size_from_codes(found, ends, prompt_bytes):
    """(bytes that arrived, whether the missing codes are one cut at one end) from which codes came back."""
    if all(found):
        return prompt_bytes, False
    if not any(found):
        return 0, False
    first_missing, last_found = found.index(False), len(found) - 1 - found[::-1].index(True)
    if first_missing > last_found:                      # the end is gone
        return ends[last_found], True
    if all(found[found.index(True):]):                  # the start is gone
        return prompt_bytes - ends[found.index(True) - 1], True
    return 0, False


def _carried_size_measurement(result, codes, ends, prompt_bytes, model, previous):
    """(status, measurement) from one answered probe: "cut" and "carried_whole" are stored, "inconclusive" is not."""
    import datetime
    from spendguard.generate.execution import CONSUMPTION_NOT_VERIFIABLE
    from spendguard.manage.token_operations import LANE_PROMPT_NOT_CONSUMED_WHOLE
    answer = result.get("text") or result.get("withheld_text")
    found = [code in answer for code in codes]
    carried, cut_at_one_end = _carried_size_from_codes(found, ends, prompt_bytes)
    # Without a vendor token count the codes are the only evidence: one end missing in an unbroken run is then a cut.
    codes_decide = result.get("prompt_consumption") == CONSUMPTION_NOT_VERIFIABLE and cut_at_one_end
    cut = result.get("reason") == LANE_PROMPT_NOT_CONSUMED_WHOLE or codes_decide
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    messages = result.get("prompt_messages") or 1
    measurement = {"measured_at": now, "model": model, "bytes_sent": prompt_bytes, "codes_planted": len(codes),
                   "codes_found": sum(found),
                   "last_code_found": max((n for n, seen in enumerate(found, 1) if seen), default=None),
                   "vendor_reported_input_tokens":
                       result.get("in_tok") if result.get("in_tok_basis") == "reported" else None,
                   "prompt_consumption": result.get("prompt_consumption"), "messages": messages,
                   "seconds": result.get("latency"),
                   "limit_evidence": "planted codes only" if codes_decide else "planted codes and vendor evidence"}
    limits = {key: value for key, value in previous.items() if key.startswith(("message_limit_", "prompt_limit_"))}
    limit = "message_limit" if messages == 1 else "prompt_limit"        # what this call can say something about
    if all(found) and not cut:
        if limits.get(f"{limit}_bytes", prompt_bytes) < prompt_bytes:   # it carried more than the old limit said
            limits = {key: value for key, value in limits.items() if not key.startswith(limit)}
        return "carried_whole", {**measurement, "carried_bytes": carried, **limits}
    if cut and cut_at_one_end:
        return "cut", {**measurement, "carried_bytes": carried, **limits,
                       f"{limit}_bytes": carried, f"{limit}_measured_at": now}
    return "inconclusive", measurement


def _send_carried_size_probe(route, provider, model, probe):
    """Make the one confirmed call and store what it proved."""
    from spendguard.generate.execution import measuring_lane_carriage
    from spendguard.manage.token_operations import (LANE_PROMPT_NOT_CONSUMED_WHOLE, LANE_PROMPT_OVER_CARRYING_LIMIT,
                                                    measured_lane_carriage, record_measured_lane_carriage)
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    text, codes, ends = probe
    with measuring_lane_carriage(), _call_corpus_accessors.resolve_calls_context(intent=CARRIED_SIZE_INTENT):
        result = _execution_accessors.resolve_call(f"{provider}:{model}", text, executor=route, sig=CARRIED_SIZE_INTENT,
                                                   no_metered_fallback=True, no_substitution=True)
    reason, error = result.get("reason"), result.get("error")
    if reason == LANE_PROMPT_OVER_CARRYING_LIMIT:
        return {"status": "refused", "error": error}
    if not (result.get("text") or result.get("withheld_text")) or (error and reason != LANE_PROMPT_NOT_CONSUMED_WHOLE):
        return {"status": "failed", "error": error or "the route returned no text"}
    status, measurement = _carried_size_measurement(result, codes, ends, len(text), model, measured_lane_carriage(route))
    if status == "inconclusive":    # the model may simply have left some codes out
        return {"status": status, "measurement": measurement,
                "error": error or "codes are missing from the reply, but nothing shows the prompt was cut"}
    record_measured_lane_carriage(route, measurement)
    return {"status": status, "measurement": measurement}


def measure_lane_carried_size(route: str, prompt_bytes: int = None, planted_codes: int = None, model: str = "",
                              confirm: bool = False, text: str = None, text_file: str = None) -> dict:
    """Measure how much text one plan route carries whole, with synthetic text and planted random codes.

    Exact text may be supplied directly or read from a file (use '-' for standard input). This returns the
    production carriage decision and its source without sending anything. The byte-count form retains its synthetic
    probe estimate and optional confirmed measurement.
    Without `confirm` nothing is sent: the reply holds the size, the estimated tokens and the estimated plan price.
    With `confirm` one real call goes through the normal call path, and what arrived is stored with its date. A cut
    prompt sets the route's carrying limit, which every later call and every route choice then uses.
    """
    from spendguard.analyze.cost_estimation import count_text_tokens
    from spendguard.generate.execution import (carrying_limit_of_lane, decide_lane_prompt_carriage,
                                               measuring_lane_carriage)
    from spendguard.manage.token_operations import measured_lane_carriage
    from spendguard.store.reference_data import all_lanes, lane_spec, reference_data_accessors
    spec = lane_spec(route)
    if not spec:
        raise ValueError(f"unknown plan route {route!r}; known routes: {', '.join(all_lanes())}")
    provider = spec["provider"]
    model = model or reference_data_accessors.resolve_configured_base(route)
    if not model:
        raise ValueError(f"no model is configured for {route!r}; pass one")
    model = model.split(":", 1)[-1]
    if text is not None or text_file is not None:
        if text is not None and text_file is not None:
            raise ValueError("pass text or text_file, not both")
        if prompt_bytes is not None or planted_codes is not None or confirm:
            raise ValueError("exact text cannot be combined with a synthetic probe or confirm")
        if text_file is not None:
            import sys
            from pathlib import Path
            text = sys.stdin.read() if text_file == "-" else Path(text_file).read_text(encoding="utf-8")
        carriage = decide_lane_prompt_carriage(route, text, model=model)
        return {"status": "size_answer", "route": route, "model": model,
                "prompt_bytes": carriage.prompt_bytes, "prompt_chars": carriage.prompt_chars,
                "would_travel_as": carriage.how, "reason": carriage.limit_source,
                "limit_bytes": carriage.limit_bytes, "limit_chars": carriage.limit_chars,
                "limit_unit": carriage.limit_unit}
    if prompt_bytes is None or planted_codes is None:
        raise ValueError("synthetic probe requires prompt_bytes and planted_codes")
    probe = _carried_size_probe_text(prompt_bytes, planted_codes)
    tokens = count_text_tokens(probe[0], provider=provider, model=model)
    plan_price, api_equivalent, price_basis = _estimated_plan_price(route, model, provider, tokens)
    with measuring_lane_carriage():
        carriage = decide_lane_prompt_carriage(route, probe[0], model=model)
    limit_bytes, limit_source = carrying_limit_of_lane(route)
    report = {"status": "estimate", "route": route, "model": model, "prompt_bytes": prompt_bytes,
              "planted_codes": planted_codes, "estimated_input_tokens": tokens,
              "estimated_plan_price_usd": plan_price, "estimated_plan_price_basis": price_basis,
              "api_price_equivalent_usd": api_equivalent, "would_travel_as": carriage.how,
              "message_limit_bytes": limit_bytes, "message_limit_source": limit_source,
              "last_measurement": measured_lane_carriage(route) or "not measured"}
    if not confirm:
        return {**report, "note": "Nothing was sent. Confirm to make one real call on this plan."}
    return {**report, **_send_carried_size_probe(route, provider, model, probe)}
