"""Persist, validate and render reconciliation batch audit verdicts."""

from ... import config

def _store_batch_audit_verdict(verdict):
    """Atomically replace this audit-owned, rebuildable verdict; report any failure."""
    import json
    import os
    import sys
    import tempfile

    path = config.HOME / "batch_completeness.json"
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            temporary = stream.name
            json.dump(verdict, stream, indent=2)
        os.replace(temporary, path)
    except Exception as exc:
        sys.stderr.write(f"[spendguard] batch completeness verdict was not stored: {type(exc).__name__}: {exc}\n")
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def read_cached_batch_verdict():
    """Read the last structured batch verdict without provider or ledger access."""
    import json
    try:
        verdict = json.loads((config.HOME / "batch_completeness.json").read_text())
        return {} if verdict is None else verdict
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}


def _validate_stored_batch_verdict(verdict):
    """Return a reason when a persisted audit does not have its required shape."""
    import datetime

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


def render_stored_period_batch_verdict(verdict):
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
    age = (datetime.datetime.now(datetime.timezone.utc) - judged).total_seconds()
    providers = verdict["providers_evaluated"]
    evaluated = [provider for provider in ("openai", "anthropic") if providers[provider]["status"] == "evaluated"]
    state = ("complete" if verdict["complete"] else "not complete") if evaluated else "not evaluated"
    period = verdict["period"]
    details = {key: verdict.get(key) for key in ("openai", "anthropic", "standing_gap")}
    for provider in ("openai", "anthropic"):
        result = details[provider]
        if isinstance(result, dict) and "error" in result:
            details[provider] = {"status": "not evaluated", "reason": result["error"]}
    return (f"batch completeness: {state}; evaluated providers {evaluated}; "
            f"providers {json.dumps(providers, sort_keys=True)}; period {period}; judged {age:.0f}s ago; "
            f"{json.dumps(details, sort_keys=True)}")


def print_current_batch_audit(audit, since):
    evaluated = [provider for provider, status in audit["providers_evaluated"].items() if status["status"] == "evaluated"]
    audit_state = ("complete" if audit["complete"] else "incomplete") if evaluated else "not evaluated"
    print(f"batch completeness for {', '.join(evaluated) or 'no providers'} since {since}: {audit_state}")
    for batch_id, reason in audit["unaccounted_reasons"].items():
        print(f"  unaccounted batch {batch_id}: {reason}")
    print(f"  standing gap: {audit['standing_gap']}")
    for provider, status in audit["providers_evaluated"].items():
        if status["status"] == "not evaluated":
            print(f"  {provider}: not evaluated: {status['reason']}")
    if "error" in audit["anthropic"]:
        print(f"  anthropic source read failed: {audit['anthropic']['error']}")
