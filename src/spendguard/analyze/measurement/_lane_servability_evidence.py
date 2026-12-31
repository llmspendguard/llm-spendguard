"""Durable servability mark expiry and audited transitions."""


def mark_models_missing_from_listing(lane, models, references, execution_accessors):
    """Retain rejections while a fresh listing omits their call identities.

    Unknown listings add no evidence. Gemini uses the ordinary call's identity composer,
    with listing validation suppressed so a dropped identity is evidence rather than an exception.
    """
    listing = references.resolve_lane_listing_model_ids(lane)
    if not listing:
        return set()
    return {model for model in models
            if (execution_accessors.resolve__compose_gemini_reasoning(model, None, listing=None)
                if lane == "gemini" else model) not in listing}


def expire_servability_marks(lane, int_config, provider_lanes, ttl_default, listing_retained_models):
    """Audit and clear expired marks; unknown timestamps remain marked for operator review."""
    from spendguard.store.call_corpus import resolve_calls_record_call
    from spendguard.store.reference_data import resolve_merge_lane_observation

    active, expired = read_active_servability_marks(lane, int_config, ttl_default, listing_retained_models)
    def audit_expired_mark(model, marked):
        if marked or model not in expired:
            raise RuntimeError("unexpected lane mark transition during expiry")
        resolve_calls_record_call(provider=provider_lanes().get(lane), model=model,
                                         kind="subscription", cost=0.0, executor=lane,
                                         intent="spendguard:lane-unserved-expired", outcome="gate_refused",
                                         disposition_reason="mark TTL expired")
    if expired:
        resolve_merge_lane_observation(lane, [], sorted(active),
                                                  audit_transition=audit_expired_mark)
    return list(expired)


def servability_mark_timestamp_expiry(stamp, ttl):
    """Interpret an observation timestamp; invalid or missing dates cannot authorize expiry.

    Legacy naive timestamps describe UTC observations, rather than the host's local time.
    The returned instant is evidence for the TTL rule only, not permission to clear a mark.
    """
    import datetime as dt
    try:
        marked = dt.datetime.fromisoformat(stamp)
        if marked.tzinfo is None:
            marked = marked.replace(tzinfo=dt.timezone.utc)
        return marked + dt.timedelta(hours=ttl)
    except (TypeError, ValueError):
        return None


def read_active_servability_marks(lane, int_config, ttl_default, listing_retained_models, *, marks=None):
    """Read the exact marks admission expires, without mutating the catalog."""
    import datetime as dt
    from spendguard.store.reference_data import resolve_lane_unserved_mark_times

    ttl = int_config("mark_ttl_hours", ttl_default, "SPENDGUARD_LANE_MARK_TTL_HOURS")
    # Admission clears expired marks with an audited write. Read-only consumers
    # must reach the same expiry verdict without performing that transition.
    # Missing or invalid timestamps remain active, matching admission's rule.
    now = dt.datetime.now(dt.timezone.utc)
    active, expired = {}, {}
    if marks is None:
        marks = resolve_lane_unserved_mark_times(lane)
    retained = listing_retained_models(lane, marks)
    for model, stamp in marks.items():
        expiry = servability_mark_timestamp_expiry(stamp, ttl)
        if expiry is None or model in retained:
            active[model] = None
            continue
        (expired if expiry <= now else active)[model] = expiry.isoformat()
    return active, expired


def merge_servability_marks_with_audit(lane, served, rejected, provider_lanes, asof=None, *, basis=None,
                                       listing_ids=None):
    """Write one ledger record for each state transition before merging catalog sets."""
    from spendguard.store.call_corpus import resolve_calls_record_call
    from spendguard.store.reference_data import resolve_merge_lane_observation
    def audit_lane_mark_transition(model, marked):
        resolve_calls_record_call(provider=provider_lanes().get(lane), model=model,
                                         kind="subscription", cost=0.0, executor=lane,
                                         intent="spendguard:lane-unserved" if marked else
                                         "spendguard:lane-unserved-cleared", outcome="gate_refused",
                                         disposition_reason=basis or ("lane model marked unserved" if marked else
                                         "lane model unserved mark cleared"))
    return resolve_merge_lane_observation(lane, served, rejected, asof=asof, listing_ids=listing_ids,
                                                      audit_transition=audit_lane_mark_transition)


def classify_servability_drop(provider, model, metered_ids, execution_accessors):
    """Tell WHY a lane stopped serving a model, from the fresh metered list: 'provider-drop' (gone from metered too),
    'lane-drop' (still metered, so the PLAN dropped it — the 10-06 case), or 'rename' with the near-match. metered_ids
    None → 'unknown' (the cross-check itself could not run). Near-match is the vendor's own closest_served (identity),
    not a meaning judgement."""
    if metered_ids is None:
        return {"kind": "unknown", "replacement": None}
    if model not in set(metered_ids):
        try:
            near = execution_accessors.resolve_closest_served(provider, model)
        except Exception:
            near = None
        if near and near != model:
            return {"kind": "rename", "replacement": near}
        return {"kind": "provider-drop", "replacement": None}
    return {"kind": "lane-drop", "replacement": None}
