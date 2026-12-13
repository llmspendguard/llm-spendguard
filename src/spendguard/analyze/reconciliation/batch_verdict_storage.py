"""Persist, validate and render reconciliation batch audit verdicts."""

from spendguard.store.configuration import active_spendguard_home, update_json

def _store_batch_audit_verdict(verdict):
    """Atomically replace this audit-owned, rebuildable verdict; report any failure."""
    import sys

    path = active_spendguard_home() / "batch_completeness.json"
    try:
        previous = read_cached_batch_verdict()
        update_json(path, lambda _: _merge_provider_batch_findings(previous, verdict),
                    reason="batch completeness verdict", required=True, replace_existing=True)
    except Exception as exc:
        sys.stderr.write(f"[spendguard] batch completeness verdict was not stored: {type(exc).__name__}: {exc}\n")


def _merge_provider_batch_findings(previous, verdict):
    """Atomically retain each evaluated provider's own evidence and period."""
    previous = previous if isinstance(previous, dict) else {}
    entries = _retained_provider_batch_findings(previous)
    for provider, status in verdict["providers_evaluated"].items():
        if status["status"] != "evaluated":
            continue
        findings = verdict[provider]
        gap_key = "standing_gap" if provider == "openai" else "anthropic_standing_gap"
        entries[provider] = _provider_batch_finding(verdict, provider, findings, gap_key)

    merged = dict(verdict, provider_findings=entries, providers_evaluated=dict(verdict["providers_evaluated"]))
    for provider, entry in entries.items():
        merged[provider] = entry["findings"]
        merged["providers_evaluated"][provider] = {"status": "evaluated"}
        gap_key = "standing_gap" if provider == "openai" else "anthropic_standing_gap"
        if entry.get("gap") is not None:
            merged[gap_key] = entry["gap"]
    merged["complete"] = merged["complete"] and all(
        entry["clean"] and entry["period"] == verdict["period"] for entry in entries.values())
    return merged


def _retained_provider_batch_findings(previous):
    entries = dict(previous.get("provider_findings", {}))
    if entries or _validate_stored_batch_verdict(previous):
        return entries
    for provider, status in previous["providers_evaluated"].items():
        if status["status"] == "evaluated":
            gap_key = "standing_gap" if provider == "openai" else "anthropic_standing_gap"
            entries[provider] = _provider_batch_finding(previous, provider, previous[provider], gap_key)
    return entries


def _provider_batch_finding(verdict, provider, findings, gap_key):
    blockers = ("error", "coverage_error", "unaccounted", "coverage_unverified", "in_progress", "unplaceable")
    return {"period": verdict["period"], "judged_at": verdict["judged_at"], "findings": findings,
            "gap": verdict.get(gap_key), "clean": not any(findings.get(key) for key in blockers)}


def read_cached_batch_verdict():
    """Read the last structured batch verdict without provider or ledger access."""
    import json
    try:
        verdict = json.loads((active_spendguard_home() / "batch_completeness.json").read_text())
        return {} if verdict is None else verdict
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}


def _validate_stored_batch_verdict(verdict):
    """Return a reason when a persisted audit does not have its required shape."""
    import datetime

    # Cached files may outlive the version that wrote them. Validate their required
    # fields before readers use them, so malformed evidence is reported as unreadable.
    required = {"period": dict, "period_label": str, "openai": dict, "anthropic": dict,
                "standing_gap": dict, "unaccounted_reasons": dict, "complete": bool,
                "providers_evaluated": dict, "judged_at": str}
    if not isinstance(verdict, dict):
        return "record must be an object"
    for field, kind in required.items():
        if type(verdict.get(field)) is not kind:
            return f"{field} is missing or has the wrong type"
    for boundary in ("since", "until"):
        if boundary not in verdict["period"] or (verdict["period"][boundary] is not None and
                                                   not isinstance(verdict["period"][boundary], str)):
            return f"period.{boundary} is missing or has the wrong type"
    provider_error = _validate_stored_provider_evaluations(verdict["providers_evaluated"])
    if provider_error:
        return provider_error
    details_error = _validate_stored_batch_details(verdict)
    if details_error:
        return details_error
    try:
        judged = datetime.datetime.fromisoformat(verdict["judged_at"].replace("Z", "+00:00"))
        if judged.utcoffset() is None:
            raise ValueError("timezone missing")
    except (ValueError, OverflowError) as exc:
        return f"judged_at is invalid: {exc}"
    return None


def _validate_stored_provider_evaluations(providers):
    for provider in ("openai", "anthropic"):
        item = providers.get(provider)
        if not isinstance(item, dict) or item.get("status") not in ("evaluated", "not evaluated"):
            return f"providers_evaluated.{provider}.status is missing or invalid"
        if item["status"] == "not evaluated" and not isinstance(item.get("reason"), str):
            return f"providers_evaluated.{provider}.reason is missing or has the wrong type"
    return None


def _validate_stored_batch_details(verdict):
    """Validate the variant-specific fields of the stored provider and gap results."""
    # Error records carry a reason instead of the fields from a successful read.
    numeric = (int, float)
    openai = verdict["openai"]
    anthropic = verdict["anthropic"]
    gap = verdict["standing_gap"]
    fields = {
        "openai": ({"error": str} if "error" in openai else
                   {"total": int, "by_status": dict, "counted": int, "counted_usd": numeric,
                    "zero_cost": int, "unaccounted": list}),
        "anthropic": ({"error": str} if "error" in anthropic else
                      {"batches": int, "counted_usd": numeric}),
        "standing_gap": ({"status": str} if gap.get("status") == "not evaluated" else
                         {"status": str, "count": int, "earliest_day": (str, type(None)),
                          "latest_day": (str, type(None)), "completed_requests": int, "provider": str,
                          "endpoints": list, "models": list, "reasons": list, "batch_ids": list, "cost": str}),
    }
    for section, schema in fields.items():
        for field, kind in schema.items():
            value = verdict[section].get(field)
            if field not in verdict[section] or not isinstance(value, kind) or isinstance(value, bool):
                return f"{section}.{field} is missing or has the wrong type"
    if gap["status"] not in ("evaluated", "not evaluated"):
        return "standing_gap.status is invalid"
    return _validate_stored_batch_entries(verdict)


def _validate_stored_batch_entries(verdict):
    openai, gap = verdict["openai"], verdict["standing_gap"]
    if "error" not in openai:
        if any(not isinstance(key, str) or type(value) is not int for key, value in openai["by_status"].items()):
            return "openai.by_status contains an invalid entry"
        if any(not isinstance(value, str) for value in openai["unaccounted"]):
            return "openai.unaccounted contains an invalid entry"
    if gap["status"] == "evaluated":
        for field in ("endpoints", "models", "reasons", "batch_ids"):
            if any(not isinstance(value, str) for value in gap[field]):
                return f"standing_gap.{field} contains an invalid entry"
    if any(not isinstance(key, str) or not isinstance(value, str)
           for key, value in verdict["unaccounted_reasons"].items()):
        return "unaccounted_reasons contains an invalid entry"
    return None


def render_stored_period_batch_verdict(verdict, now=None):
    """Render the stored period audit without fetching providers or reading the ledger."""
    import datetime
    import json
    if verdict is None:
        return ("batch completeness: not evaluated — run `spendguard saas reconcile`; "
                "evaluated providers []; not evaluated providers: openai, anthropic")
    reason = _validate_stored_batch_verdict(verdict)
    if reason:
        return (f"batch completeness: not evaluated (stored verdict unreadable): {reason}; "
                "evaluated providers []; not evaluated providers: openai, anthropic")
    judged = datetime.datetime.fromisoformat(verdict["judged_at"].replace("Z", "+00:00"))
    now = datetime.datetime.now(datetime.timezone.utc) if now is None else now
    age = (now - judged).total_seconds()
    providers = verdict["providers_evaluated"]
    evaluated = [provider for provider in ("openai", "anthropic") if providers[provider]["status"] == "evaluated"]
    state = ("complete" if verdict["complete"] else "not complete") if evaluated else "not evaluated"
    period = verdict["period"]
    details = {key: verdict.get(key) for key in ("openai", "anthropic", "standing_gap")}
    if "anthropic_standing_gap" in verdict:
        details["anthropic_standing_gap"] = verdict["anthropic_standing_gap"]
    for provider in ("openai", "anthropic"):
        result = details[provider]
        # A provider can have both a source error and retained batch evidence.
        # Keep that evidence visible when its batch list was evaluated.
        if isinstance(result, dict) and "error" in result and providers[provider]["status"] != "evaluated":
            details[provider] = {"status": "not evaluated", "reason": result["error"]}
    provider_lines = _render_provider_batch_ages(verdict, now)
    return (f"batch completeness: {state}; evaluated providers {evaluated}; "
            f"providers {json.dumps(providers, sort_keys=True)}; period {period}; judged {age:.0f}s ago; "
            f"{json.dumps(details, sort_keys=True)}; {'; '.join(provider_lines)}")


def _render_provider_batch_ages(verdict, now):
    import datetime
    lines = []
    for provider, entry in verdict.get("provider_findings", {}).items():
        timestamp = datetime.datetime.fromisoformat(entry["judged_at"].replace("Z", "+00:00"))
        lines.append(f"{provider}: period {entry['period']}; judged {(now - timestamp).total_seconds():.0f}s ago")
    return lines


def _print_anthropic_batch_audit_details(audit):
    """Render every retained Anthropic finding, including source and coverage failures."""
    anthropic = audit["anthropic"]
    if anthropic.get("coverage_error"):
        print(f"  anthropic coverage error: {anthropic['coverage_error']}")
    for category in ("unaccounted", "coverage_unverified", "in_progress", "unplaceable"):
        for batch_id, reason in anthropic.get(category, {}).items():
            print(f"  anthropic {category} batch {batch_id}: {reason}")
    if "anthropic_standing_gap" in audit:
        print(f"  anthropic standing gap: {audit['anthropic_standing_gap']}")
    if "error" in anthropic:
        print(f"  anthropic source read failed: {anthropic['error']}")


def print_current_batch_audit(audit, since):
    evaluated = [provider for provider, status in audit["providers_evaluated"].items() if status["status"] == "evaluated"]
    audit_state = ("complete" if audit["complete"] else "incomplete") if evaluated else "not evaluated"
    print(f"batch completeness for {', '.join(evaluated) or 'no providers'} since {since}: {audit_state}")
    for batch_id, reason in audit["unaccounted_reasons"].items():
        print(f"  unaccounted batch {batch_id}: {reason}")
    print(f"  standing gap: {audit['standing_gap']}")
    _print_anthropic_batch_audit_details(audit)
    for provider, status in audit["providers_evaluated"].items():
        if status["status"] == "not evaluated":
            print(f"  {provider}: not evaluated: {status['reason']}")
