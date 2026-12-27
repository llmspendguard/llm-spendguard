"""Admission control for ordinary calls whose subscription lane is exhausted."""
from spendguard.generate.execution import execution_accessors as _execution_accessors
import os

from spendguard.platform import platform_accessors as _platform_accessors
from ... import config, lane_registry, overage
from spendguard.store.reference_data import reference_data_accessors


def hosting_plan_lane():
    """Resolve the hook's hosting subscription from its host override or the existing lane registry."""
    if os.getenv("SPENDGUARD_HOOK_HOST") == "codex":
        return "codex"
    configured = config._cfg_get("agent_spawn_gate", "plan_lane", None)
    if configured:
        return configured
    marked = [row["lane"] for row in lane_registry.LANES if row.get("subagent_host")]
    if len(marked) != 1:
        raise RuntimeError("lane_registry must mark exactly one subagent_host, or configure agent_spawn_gate.plan_lane")
    return marked[0]


def hosting_plan_in_near_cap_band(hosting_lane, near_cap_remaining_pct):
    """Shared subagent-route policy using the existing overage and cached headroom sources."""
    if hosting_lane != "codex" and overage.current_overage_status().get("on_overage_now"):
        return True
    row = next((item for item in _platform_accessors.resolve_lane_headroom(do_fetch=False)
                if item.get("lane") == hosting_lane), None)
    return bool(row and row.get("known") and row.get("remaining_pct") is not None
                and float(row["remaining_pct"]) <= near_cap_remaining_pct)


def _threshold():
    return float(config._cfg_get("plan_admission", "remaining_pct", 0.0) or 0.0)


def _shed_set():
    """Lanes to PROACTIVELY shed from — treated as at-risk even when NOT capped, so substitutable work routes to the
    other free lanes to PRESERVE this plan's quota (e.g. keep the claude-code weekly window for the agent). Provider-
    agnostic + user-controlled via advisor.shed_lanes (comma list of lane names). Empty = shed only when actually
    capped/on overage. Delegates to config.shed_lanes() — the ONE parser of this knob, shared with the bandit
    (route_utility.rank_lanes) so admission-control and load-balance can never disagree about which lanes are shed."""
    return config.shed_lanes()


def lane_risk(lane):
    """Structured plan-axis risk; unknown is not treated as exhausted. A lane is 'at risk' (shed-from) when its plan is
    capped, on paid overage, OR the operator listed it in advisor.shed_lanes (proactive quota preservation — any
    provider, not just claude). `test_isolated` is RECORDED on the output as provenance: the overage probe is skipped
    under SPENDGUARD_TEST_ISOLATED, and that gating env is reported here so the risk verdict is reproducible rather than
    silently host-dependent."""
    test_isolated = bool(os.getenv("SPENDGUARD_TEST_ISOLATED"))   # explicit + recorded (below) — not a hidden env gate
    lane_rows = _platform_accessors.resolve_lane_headroom(do_fetch=False)
    row = next((r for r in lane_rows if r.get("lane") == lane), None)
    remaining = row.get("remaining_pct") if row else None
    capped = bool(row and row.get("known") and remaining is not None and float(remaining) <= _threshold())
    spec = lane_registry.lane_spec(lane) or {}
    overage_status = (overage.current_overage_status()
                      if not test_isolated and spec.get("subagent_host") else None)
    paid_overage = bool(overage_status and overage_status.get("on_overage_now") is True)
    overage_unknown = bool(overage_status and overage_status.get("on_overage_now") is None)
    proactive_shed = lane in _shed_set()
    return {"lane": lane, "remaining_pct": remaining, "known": bool(row and row.get("known")),
            "capped": capped, "paid_overage": paid_overage, "overage_unknown": overage_unknown,
            "proactive_shed": proactive_shed,
            "test_isolated": test_isolated, "at_risk": capped or paid_overage or proactive_shed,
            "lane_health": {lane_row.get("lane"): lane_row for lane_row in lane_rows if lane_row.get("lane")}}


def _ready(lane):
    """Is `lane` usable as a substitute right now? Enabled, auth not confirmed-down, and its own plan not at-risk.
    OPTIMISTIC on auth: 'ok' (confirmed) AND 'unknown' (a lane whose CLI has no cheap status probe — gemini/zai/kimi
    read 'unknown', which is NOT a logout) are both try-able; only a confirmed logout / missing CLI / unreadable probe
    is excluded. An 'unknown' lane that is actually down fails over gracefully via the reactive ladder — strictly better
    than never routing to it (the old `auth != "ok"` gate excluded every no-status-probe lane, leaving only codex able
    to absorb a shed)."""
    from ... import reliability
    provider = reference_data_accessors.resolve_lane_provider(lane)
    from spendguard.generate.execution import exact_lane_state_gates as _exact_lane_state_gates
    health = all((r.get("kind"), r.get("resource")) not in {("lane", lane), ("metered", provider)}
                 for r in reliability.health_reds())
    if _exact_lane_state_gates(health=health)["health"]["status"] == "fail":
        return False
    if _exact_lane_state_gates(lane_cooling=_execution_accessors.resolve__lane_cooling(lane))["lane-cooling"]["status"] == "fail":
        return False
    row = next((r for r in _platform_accessors.resolve_lanes_status().get("lanes", []) if r.get("lane") == lane), {})
    auth = {"unknown": None, "ok": True}.get(row.get("auth"), False)
    gates = _exact_lane_state_gates(enabled=bool(row.get("enabled")), auth=auth)
    if any(gates[name]["status"] == "fail" for name in ("executor-disabled", "auth")):
        return False
    risk = lane_risk(lane)
    headroom = False if risk["at_risk"] else (True if risk.get("known") else None)
    return _exact_lane_state_gates(headroom=headroom)["headroom"]["status"] != "fail"


def _best_ready_alt_lane(primary, tier="cheap", excluded=None, prompt=None, system=None):
    """The best READY alternative lane to `primary` — a DIFFERENT provider's lane that can serve, ranked by
    route_utility (headroom / least-loaded → spread the shed across free plans, never pile it on one). Returns
    (lane, model) or None. This is the AVAILABILITY core shared by decide()'s fallback tier and ready_meta_model: an
    UNPROVEN but SUBSTITUTABLE call can still be SERVED on a ready free lane rather than refused, because the caller
    declared the model substitutable (a pinned / measurement call never reaches here). $0 (cached status), never raises.
    A lane that cannot carry `prompt` whole is not an alternative."""
    from spendguard.generate.execution import lane_carries_prompt
    from ... import route_utility
    ready = []
    excluded = set(excluded or ())
    for lane in reference_data_accessors.resolve_lanes():
        if lane == primary or lane in excluded or not _ready(lane) or not lane_carries_prompt(lane, prompt, system):
            continue
        m = (reference_data_accessors.resolve_lane_model_for_tier(lane, tier)
             or reference_data_accessors.resolve_configured_base(lane))
        if m:
            ready.append((lane, m))
    if not ready:
        return None
    snapshot = {r["lane"]: r for r in _platform_accessors.resolve_lane_headroom(do_fetch=False)}
    ranked = route_utility.rank_lanes([
        snapshot.get(lane, {"lane": lane, "provider": reference_data_accessors.resolve_lane_provider(lane), "known": False,
                            "remaining_pct": None, "reset_ts": None})
        for lane, _m in ready])
    order = {row["lane"]: n for n, row in enumerate(ranked) if row.get("available")}
    pick = sorted((it for it in ready if it[0] in order), key=lambda it: order[it[0]])
    return pick[0] if pick else None


def _admission_base_reason(risk):
    """The admission reason CLASS for a shed/redirect, correct for EVERY trigger — so a proactive shed is never
    mislabelled a 'quota admission' and an unknown headroom never renders 'None% remaining'. Shared by both decide()
    redirect tiers so their reason strings cannot drift, and because the shed REPORTING classifies a shed by this
    string: paid-overage (real money avoided) vs quota/proactive (quota preserved) are DIFFERENT axes and must not be
    conflated (surfaced by a 2-vendor honestreview finding, 2026-10-10)."""
    if risk.get("paid_overage"):
        return "plan paid-overage admission"
    if risk.get("proactive_shed") and not risk.get("capped"):
        return "proactive shed (advisor.shed_lanes)"
    rp = risk.get("remaining_pct")
    return f"plan quota admission ({rp}% remaining)" if rp is not None else "plan quota admission"


def _admission_reason_class(risk):
    if risk.get("paid_overage"):
        return "paid-overage-admission"
    if risk.get("proactive_shed") and not risk.get("capped"):
        return "proactive-shed"
    return "quota-admission"


def decide(model, intent, auth_over_quota=False, prompt=None, system=None):
    """Return a zero-spend routing decision for a labelled, substitutable call.

    Alternatives come only from the existing propose→confirm registry: the agentic meaning decision has already
    happened. This hot path performs fixed structured filtering and never invents interchangeability.
    """
    from spendguard.generate.execution import lane_carries_prompt
    from ... import lane_balance
    provider = _execution_accessors.resolve_provider_for(model)
    primary = _execution_accessors.resolve__LANES().get(provider, (None,))[0]
    if not primary:
        return {"action": "keep", "model": model, "risk": None, "candidate_estimates": None}
    risk = lane_risk(primary)
    if not risk["at_risk"]:
        return {"action": "keep", "model": model, "risk": risk, "candidate_estimates": []}
    token_costs = lane_balance.plan_redirect_token_costs(intent)
    share_failures = []
    share_excluded = set()

    eligible, ranked = lane_balance.confirmed_plan_redirects(
        intent, primary, _ready, _platform_accessors.resolve_lane_headroom(do_fetch=False))
    if eligible:
        for lane, chosen in eligible:
            if not lane_carries_prompt(lane, prompt, system):
                continue
            if not lane_balance.plan_redirect_candidate_admitted(
                    lane, chosen, primary, _ready, token_costs, auth_over_quota, share_failures, share_excluded):
                continue
            why = _admission_base_reason(risk)
            return {"action": "redirect", "model": chosen, "lane": lane, "reason": why,
                    "reason_class": _admission_reason_class(risk),
                    "requested_model": model, "risk": risk, "candidate_estimates": ranked,
                    "share_failures": share_failures}
    # AVAILABILITY FALLBACK — the proper shed. No PROVEN substitute exists for this intent, but this is a SUBSTITUTABLE
    # call (a caller model-pin / measurement never reaches decide — the `not _caller_model_pin` gate in _execution_accessors.resolve_call),
    # so SERVE it on the best READY alternative lane instead of refusing. The proven substitute above is PREFERRED
    # (quality-measured); this tier serves substitutable work on any ready free lane (same ranking ready_meta_model
    # uses), which is what lanes are FOR. Only refuse when NOTHING ready can serve. Config-gated
    # (plan_admission.availability_fallback, default on) so the old proven-only posture is one setting away.
    if str(config._cfg_get("plan_admission", "availability_fallback", True)).strip().lower() not in ("0", "false", "no", "off"):
        carriage_args = {}
        if share_excluded:
            carriage_args["excluded"] = share_excluded
        if prompt is not None or system is not None:
            carriage_args.update(prompt=prompt, system=system)
        alt = _best_ready_alt_lane(primary, **carriage_args)
        while alt:
            lane, chosen = alt
            if not lane_balance.plan_redirect_candidate_admitted(
                    lane, chosen, primary, _ready, token_costs, auth_over_quota, share_failures, share_excluded):
                carriage_args["excluded"] = share_excluded
                alt = _best_ready_alt_lane(primary, **carriage_args)
                continue
            why = _admission_base_reason(risk) + " → ready lane (substitutable, no confirmed substitute)"
            return {"action": "redirect", "model": chosen, "lane": lane, "reason": why,
                    "reason_class": _admission_reason_class(risk), "requested_model": model,
                    "risk": risk, "candidate_estimates": None, "share_failures": share_failures}
    # No ready alternative. A PROACTIVELY-shed lane (in advisor.shed_lanes but NOT actually capped/on overage) is still
    # AVAILABLE — shedding is a PREFERENCE, so with nowhere to shed to we KEEP using it rather than refuse. Only a truly
    # capped / paid-overage lane cannot serve, so it refuses (never fail open onto the exhausted lane).
    if risk.get("proactive_shed") and not (risk.get("capped") or risk.get("paid_overage")):
        return {"action": "keep", "model": model, "risk": risk, "candidate_estimates": None}
    reason = "plan is capped/on paid overage and no ready lane can serve this substitutable call"
    if share_failures:
        reason += "; protected lanes: " + "; ".join(
            f"{failure['lane']}: {failure['error']}" for failure in share_failures)
    return {"action": "refuse", "model": model, "lane": primary,
            "reason": reason, "risk": risk, "candidate_estimates": [], "share_failures": share_failures}


def ready_meta_model(default_model, prompt=None, system=None):
    """Pick the model for a spendguard-INTERNAL meta/discretionary call (the batchable judge, the served-model
    resolver, best-value synthesis) that rides a READY provider. Provider-AGNOSTIC by design: for spendguard's own
    cheap meta judgements the model is NOT the measurement — any sufficiently-cheap ready provider will do, and the
    point is to exploit the best of N configured providers rather than bleed on, or be REFUSED by, one capped plan
    (the batchable judge was refused under claude-code paid-overage, which left the lane-eligibility figure dark).

    Returns `default_model` when its lane is not at-risk (nothing to change); otherwise the best ready alternative via
    the shared _best_ready_alt_lane (a $0 lane with headroom preferred); else `default_model` (degrade — never refuse a
    meta judgement). It SKIPS decide()'s proven-substitute PREFERENCE tier and goes straight to the availability core:
    a meta judgement is not a measurement, so it needs no per-intent quality proof. (decide() prefers a proven
    substitute first, then falls back to the same availability core for substitutable USER calls.) $0 (cached lane
    status). Never raises — a meta call must not break on a routing read."""
    try:
        prov = _execution_accessors.resolve_provider_for(default_model)
        primary = _execution_accessors.resolve__LANES().get(prov, (None,))[0]
        from spendguard.generate.execution import lane_carries_prompt
        if not primary or (not lane_risk(primary)["at_risk"] and lane_carries_prompt(primary, prompt, system)):
            return default_model                          # the default's own plan is healthy → keep it
        alt = _best_ready_alt_lane(primary, tier="cheap", prompt=prompt, system=system)  # shared availability core (same as decide's fallback)
        return alt[1] if alt else default_model           # no other ready provider → degrade, let the normal path handle it
    except Exception:
        return default_model


def risks():
    return [lane_risk(spec["lane"]) for spec in lane_registry.LANES]
from . import admission_accessors as _admission_accessors
_admission_accessors.set__best_ready_alt_lane_resolver(lambda *a, **k: _best_ready_alt_lane(*a, **k))
_admission_accessors.set__ready_resolver(lambda *a, **k: _ready(*a, **k))
_admission_accessors.set_decide_resolver(lambda *a, **k: decide(*a, **k))
_admission_accessors.set_ready_meta_model_resolver(lambda *a, **k: ready_meta_model(*a, **k))
_admission_accessors.set_risks_resolver(lambda *a, **k: risks(*a, **k))
