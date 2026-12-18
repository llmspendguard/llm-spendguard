"""Fixed-format shape checks for durable spend deadletter rows."""

SPEND_DEADLETTER_LEGACY_CHARGE_FIELDS = ("provider", "model", "kind", "cost")
SPEND_DEADLETTER_BILLED_ENVELOPE_FIELDS = frozenset(("violation", "scope_label", "late"))


def spend_deadletter_billed_shape_reason(failure):
    """Name incomplete billed-violation envelopes."""
    from spendguard.store.configuration import BILLED_VIOLATION_REQUIRED_FIELDS, billed_violation_fields_complete
    if not isinstance(failure, dict):
        return "billed violation delivery failure is not an object; missing fields: " + ", ".join(sorted(SPEND_DEADLETTER_BILLED_ENVELOPE_FIELDS))
    missing = SPEND_DEADLETTER_BILLED_ENVELOPE_FIELDS - failure.keys()
    violation = failure.get("violation")
    if missing or not billed_violation_fields_complete(violation):
        missing_violation = BILLED_VIOLATION_REQUIRED_FIELDS - (violation.keys() if isinstance(violation, dict) else set())
        details = []
        if missing:
            details.append("missing envelope fields: " + ", ".join(sorted(missing)))
        if missing_violation:
            details.append("missing violation fields: " + ", ".join(sorted(missing_violation)))
        return "incomplete billed violation delivery failure; " + "; ".join(details)
    return None


def spend_deadletter_legacy_shape_reason(payload):
    """Name incomplete legacy charge rows."""
    missing = set(SPEND_DEADLETTER_LEGACY_CHARGE_FIELDS) - payload.keys()
    if missing:
        return "unrecognized spool row; missing charge fields: " + ", ".join(sorted(missing)) + "; row keys: " + ", ".join(sorted(payload))
    return None


def spend_deadletter_event_shape_reason(payload):
    """Name an event with an unsupported shape."""
    if payload.get("event") is not None and not isinstance(payload["event"], dict):
        return "spend event is not an object"
    return None


def spend_deadletter_row_shape_reason(payload):
    """Classify row formats in the same precedence used by replay."""
    if not isinstance(payload, dict):
        return "spool JSON value is not an object"
    if payload.get("realtime_log_gap"):
        return "realtime log capture gap requires review"
    if payload.get("batch_calls_gap"):
        return "batch calls capture gap requires review"
    if "codex_session_lease" in payload:
        if not isinstance(payload["codex_session_lease"], dict):
            return "codex session lease is not an object"
        return None
    event_reason = spend_deadletter_event_shape_reason(payload)
    if event_reason:
        return event_reason
    if "billed_violation_delivery_failure" in payload:
        return spend_deadletter_billed_shape_reason(payload["billed_violation_delivery_failure"])
    if payload.get("event") is None:
        return spend_deadletter_legacy_shape_reason(payload)
    return None
