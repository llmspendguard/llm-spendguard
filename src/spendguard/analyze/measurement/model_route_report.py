"""Offline exact-model route evidence across subscription lanes and metered API."""

# This report is an offline view of independently sourced evidence. Lane
# observations are drawn from recorded subscription executions, whereas the
# metered side combines catalog, price and credential checks. Neither path
# dispatches a request to a provider or substitutes a different model ID.
# Historical successes provide context, but the current verdict uses the
# recent observation window. A missing or failed read is not a rejection.

_EXACT_ROUTE_REQUEST_CONDITIONS = (
    "lane enabled for this request and images supported",
    "prompt size within lane ceiling",
    "schema and metered-fallback policy permit lane dispatch",
    "projected request fits plan quota",
    "request deadline permits execution",
    "admission candidate matches the request and ranks available under pace, reserve and lane avoidance policies",
)


def retired_successor_disclosure(model, record_lookup):
    """Describe the curated successor without substituting it into dispatch."""
    from spendguard.store.reference_data import price_for_date_from_record

    record = record_lookup(model)
    successor = (record or {}).get("successor")
    if not successor:
        return None
    target_id = successor["id"]
    target = record_lookup(target_id)
    return {"id": target_id, "same_model": record.get("retired_alias_of") == target_id,
            "historical_price": price_for_date_from_record(record),
            "successor_price": price_for_date_from_record(target),
            "successor_price_error": (target or {}).get("price_error")}


def _format_retired_rate_card(card):
    """Show both published token rates, preserving unknown prices as unpriced."""
    if not card:
        return "unpriced"
    return f"${card['in_']} input / ${card['out']} output per million tokens"


def format_retired_successor_line(row):
    """Format a successor disclosure when the catalog contains one."""
    successor = row.get("successor")
    if not successor:
        return None
    relation = "same model" if successor["same_model"] else "different model"
    old_rate = _format_retired_rate_card(successor["historical_price"])
    new_rate = _format_retired_rate_card(successor["successor_price"])
    # A published rate can coexist with a documented source disagreement.
    # Keep that evidence beside the rate rather than presenting it as settled.
    dispute = successor.get("successor_price_error")
    return (f"      successor: {successor['id']} ({relation}); "
            f"{row['model']}: {old_rate}; {successor['id']}: {new_rate}"
            + (f"; price problem: {dispute}" if dispute else ""))


def _route_served_check(provider, model):
    from spendguard.store.reference_data import route_live_model_ids

    ids = route_live_model_ids(provider)
    return "unchecked" if ids is None else ("served" if model in ids else "stale")


def _route_price_check(provider, model):
    from spendguard.store.reference_data import route_model_price
    from spendguard.store.reference_data import route_price_unknown_error

    card = route_model_price(model, provider=provider)
    if card.get("provider") != provider:
        raise route_price_unknown_error("price belongs to another provider")


def _preflight_note(served, corrected, priced, check_id):
    if served == "stale" and corrected:
        return f"STALE id — use '{corrected}' (currently-served same model)"
    if served == "stale":
        return "STALE id — no served equivalent found; fix the id before spending"
    if not priced:
        return f"UNPRICED ({check_id}) — add it to pricing.py (≥2 sources) before spending"
    if served == "unchecked":
        return "unchecked (catalog not synced) — proceeds; `spendguard sync-catalog` to validate the id is live"
    return "ok — served + priced"


def _route_lane_evidence(lane, provider, model):
    """Read only observations with explicit subscription executor provenance."""
    # The generic servability reader also supports legacy provider inference.
    # It is insufficient for claiming that a particular plan served a model.
    from .lane_servability import observed_lane_models
    from spendguard.store.reference_data import route_lane_base

    from .exact_route_gate_report import _collect_offline_route_lane
    import sys

    return _collect_offline_route_lane(lane, provider, model, sys.modules[__name__],
                                       observed_lane_models, route_lane_base, _EXACT_ROUTE_REQUEST_CONDITIONS)


def _exact_route_observation_verdict(model, observation, detail):
    if model in observation.get("served", ()):
        return "served"
    if model in observation.get("rejected", ()):
        return "rejected"
    if detail.get("recent_fail", 0):
        return "observed-failures-inconclusive"
    return "unavailable" if detail.get("total_ok", 0) or detail.get("total_fail", 0) else "never_observed"


def _exact_route_lane_unavailable(lane, provider, model, error_class):
    from spendguard.store.reference_data import route_lane_base

    return {"lane": lane, "provider": provider, "declared_base": route_lane_base(lane) == model,
            "status": "unavailable", "error_class": error_class, "verdict": None,
            "cost_axis": "plan-covered ($0 billed)"}


def _strict_servability_mark_times(lane):
    """Read the catalog fresh, distinguishing an absent catalog from a failed read."""
    import json
    from spendguard.store.reference_data import route_catalog_cache, route_catalog_lane_mark_times

    try:
        with open(route_catalog_cache) as source:
            data = json.load(source)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("catalog root must be an object")
    ids = (data.get("lane_unserved") or {}).get(lane)
    return route_catalog_lane_mark_times(data, lane, ids)


def _exact_route_active_mark(lane, provider, model):
    """Use admission's expiry calculation without performing its audited writes."""
    from ._lane_servability_evidence import read_active_servability_marks
    from .lane_servability import _int_cfg, _LANE_MARK_TTL_HOURS_DEFAULT, unlisted_servability_mark_models
    from spendguard.store.reference_data import route_lane_base

    try:
        marks = _strict_servability_mark_times(lane)
        active, _ = read_active_servability_marks(lane, _int_cfg, _LANE_MARK_TTL_HOURS_DEFAULT,
                                                 unlisted_servability_mark_models, marks=marks)
    except Exception as exc:
        from spendguard.analyze.cost_estimation import stop_or_locked
        if stop_or_locked(exc):
            raise
        return _exact_route_lane_unavailable(lane, provider, model, type(exc).__name__)
    if model in active:
        return {"lane": lane, "provider": provider, "declared_base": route_lane_base(lane) == model,
                "status": "measured", "verdict": "rejected", "rejection_expires_at": active[model],
                "cost_axis": "plan-covered ($0 billed)"}
    return None


def _route_metered_evidence(spec, provider, model):
    """Report catalog, price and credential evidence for the exact metered ID."""
    from spendguard.manage.admission import exact_route_preflight, route_metered_readiness
    from spendguard.store.reference_data import route_model_price

    try:
        check = exact_route_preflight(spec, False, exact_offline=True)
        card = route_model_price(model, provider=provider) if check["priced"] else None
        credentials = route_metered_readiness(model)
    except Exception as exc:
        from spendguard.analyze.cost_estimation import stop_or_locked
        if stop_or_locked(exc):
            raise
        return _unavailable_metered_route(model, exc)
    if credentials.get("provider") != provider:
        credentials = {**credentials, "armed": False, "status": "provider-mismatch"}
    availability = ("unavailable" if not check["priced"] or not credentials["armed"] or check["served"] == "stale"
                    else "unknown" if check["served"] == "unchecked" else "served")
    return {"status": "measured", "served": check["served"], "priced": check["priced"], "price": card,
            "credentials": credentials, "availability": availability, "exact_id": model, "cost_axis": "billed"}


def _unavailable_metered_route(model, exc):
    return {"status": "unavailable", "error_class": type(exc).__name__, "served": None,
            "priced": None, "price": None, "credentials": None, "availability": "unavailable",
            "exact_id": model, "cost_axis": "billed"}


def _parse_exact_route_spec(model):
    if not isinstance(model, str) or model.count(":") != 1:
        raise ValueError("model must be provider:model with non-empty provider and model")
    provider, model_id = model.split(":")
    if not provider or not model_id or any(part != part.strip() or any(c.isspace() for c in part)
                                            for part in (provider, model_id)):
        raise ValueError("model must be provider:model with non-empty provider and model")
    return provider, model_id


def _metered_route_is_available(metered):
    return metered["served"] == "served" and metered["priced"] and metered["credentials"]["armed"]


def _exact_route_unavailable_sources(lanes, metered):
    """Name every source whose evidence cannot establish current availability."""
    unavailable = [entry["lane"] for entry in lanes
                   if entry["status"] == "unavailable" or entry["verdict"] == "unavailable"]
    if metered["status"] == "unavailable":
        unavailable.append("metered")
    return unavailable


def _exact_route_catalog_unknown(metered):
    """An unchecked catalog cannot establish that an otherwise usable route exists."""
    return metered["served"] == "unchecked" and metered["priced"] and metered["credentials"]["armed"]


def _metered_route_summary(lanes):
    reasons = _historical_lane_rejections(lanes)
    if reasons:
        return "served before, not admitted now: " + ", ".join(reasons) + "; metered serves it (billed)"
    if any(entry.get("total_ok") is None for entry in lanes):
        return "metered serves it (billed); lane availability unknown"
    if any(entry["verdict"] != "rejected" for entry in lanes):
        return "metered serves it (billed); lane availability unknown"
    return "no lane has served this model; metered only (billed)"


def _historical_lane_rejections(lanes):
    return [f"{entry['lane']}: {entry.get('selection_exclusion') or 'not admitted'}"
            for entry in lanes if entry.get("total_ok", 0)]


def _exact_route_selected_lanes(lanes):
    return [entry["lane"] for entry in lanes
            if entry["verdict"] == "served" and not entry.get("selection_exclusion")]


def _summarize_exact_route_evidence(lanes, metered):
    """Summarize evidence gaps before advertising any measured routes."""
    # Do not turn a missing read into a negative route claim. An unchecked
    # catalog is likewise unknown even when pricing and credentials are ready.
    served = _exact_route_selected_lanes(lanes)
    unavailable = _exact_route_unavailable_sources(lanes, metered)
    if unavailable:
        return "evidence unavailable for " + ", ".join(unavailable)
    if served:
        return "$0 routes with positive evidence: " + ", ".join(served)
    if _metered_route_is_available(metered):
        return _metered_route_summary(lanes)
    if _exact_route_catalog_unknown(metered):
        return "metered availability unknown (catalog unchecked)"
    if any(entry["verdict"] in ("served", "never_observed", "observed-failures-inconclusive") for entry in lanes):
        return "lane availability unknown (insufficient observations)"
    return "no route"


def exact_model_route_report(model: str):
    """Report offline evidence for an exact provider:model, without dispatch or substitution."""
    provider, model_id = _parse_exact_route_spec(model)
    from spendguard.store.reference_data import route_lane_provider, route_lanes

    lanes = [_route_lane_evidence(lane, provider, model_id) for lane in route_lanes()
             if route_lane_provider(lane) == provider]
    metered = _route_metered_evidence(model, provider, model_id)
    return {"model": model, "nature": "Snapshot from recorded evidence and read-only checks; candidate ranking "
            "(pace, reserve, competing lanes) and request-dependent gates are conditions decided only by admission "
            "at call time.", "lanes": lanes, "metered": metered,
            "summary": _summarize_exact_route_evidence(lanes, metered)}
