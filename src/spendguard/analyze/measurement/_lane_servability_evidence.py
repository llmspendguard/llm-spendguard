"""Durable servability mark expiry and audited transitions."""


def expire_servability_marks(lane, int_config, provider_lanes, ttl_default):
    """Audit and clear expired marks; unknown timestamps remain marked for operator review."""
    import datetime as dt
    from spendguard.store.call_corpus import call_corpus_accessors as corpus
    from spendguard.store.reference_data import reference_data_accessors as references

    ttl = int_config("mark_ttl_hours", ttl_default, "SPENDGUARD_LANE_MARK_TTL_HOURS")
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=ttl)
    marks = references.resolve_lane_unserved_mark_times(lane)
    expired = []
    for model, stamp in marks.items():
        try:
            marked = dt.datetime.fromisoformat(stamp)
            if marked.tzinfo is None:
                marked = marked.replace(tzinfo=dt.timezone.utc)
        except (TypeError, ValueError):
            continue
        if marked <= cutoff:
            expired.append(model)
    def audit_expired_mark(model, marked):
        if marked or model not in expired:
            raise RuntimeError("unexpected lane mark transition during expiry")
        corpus.resolve_calls_record_call(provider=provider_lanes().get(lane), model=model,
                                         kind="subscription", cost=0.0, executor=lane,
                                         intent="spendguard:lane-unserved-expired", outcome="gate_refused",
                                         disposition_reason="mark TTL expired")
    if expired:
        references.resolve_merge_lane_observation(lane, [], sorted(set(marks) - set(expired)),
                                                  audit_transition=audit_expired_mark)
    return expired


def merge_servability_marks_with_audit(lane, served, rejected, provider_lanes, asof=None):
    """Write one ledger record for each state transition before merging catalog sets."""
    from spendguard.store.call_corpus import call_corpus_accessors as corpus
    from spendguard.store.reference_data import reference_data_accessors as references
    def audit_lane_mark_transition(model, marked):
        corpus.resolve_calls_record_call(provider=provider_lanes().get(lane), model=model,
                                         kind="subscription", cost=0.0, executor=lane,
                                         intent="spendguard:lane-unserved" if marked else
                                         "spendguard:lane-unserved-cleared", outcome="gate_refused",
                                         disposition_reason="lane model marked unserved" if marked else
                                         "lane model unserved mark cleared")
    return references.resolve_merge_lane_observation(lane, served, rejected, asof=asof,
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

