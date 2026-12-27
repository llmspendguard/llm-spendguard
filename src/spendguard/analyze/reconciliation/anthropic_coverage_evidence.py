"""Classify retained Anthropic result coverage and place gaps by UTC day."""
from contextvars import ContextVar

anthropic_coverage_capture = ContextVar("anthropic_coverage_capture", default=None)


def capture_anthropic_evidence_from(callback, evidence=None):
    """Capture evidence while the existing provider fetch runs."""
    if evidence is None:
        evidence = {}
    evidence.setdefault("failures", {})
    token = anthropic_coverage_capture.set(evidence)
    try:
        return callback(), evidence
    finally:
        anthropic_coverage_capture.reset(token)


def apply_anthropic_coverage_audit(audit, batches, cache, failures, since, until):
    """Add coverage evidence without changing measured dollars or prior completeness."""
    anthropic = audit["anthropic"]
    if batches is None:
        return
    try:
        coverage = classify_anthropic_batch_coverage(batches, cache, failures or {}, since, until)
    except Exception as exc:
        anthropic["coverage_error"] = str(exc)
        audit["providers_evaluated"]["anthropic"] = {"status": "evaluated"}
        audit["complete"] = False
        return
    anthropic.update({key: coverage[key] for key in ("verified", "unaccounted", "coverage_unverified", "in_progress", "unplaceable")})
    audit["anthropic_standing_gap"] = coverage["standing_gap"]
    audit["providers_evaluated"]["anthropic"] = {"status": "evaluated"}
    audit["complete"] = audit["complete"] and not anthropic["unaccounted"] and not anthropic["coverage_unverified"] and not anthropic["in_progress"] and not anthropic["unplaceable"]


def _anthropic_coverage_placement(batch):
    import datetime
    from .reconcile_openai import day

    value = batch.get("created_at")
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return day({"created_at": parsed.timestamp()})
    except (AttributeError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise ValueError(f"batch {batch['id']!r} created_at {value!r}: {exc}") from exc


def _anthropic_coverage_category(batch, record, failure, present):
    if present and batch.get("processing_status") != "ended":
        return "in_progress", "in progress"
    count = (batch.get("request_counts") or {}).get("succeeded")
    priced = record.get("coverage_priced_results") if record is not None else 0
    unpriced = record.get("unpriced_results", 0) if record is not None else 0
    if not present:
        return "coverage_unverified", "batch absent from provider list"
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        return "coverage_unverified", "no usable succeeded count"
    if failure is not None and count > 0:
        return ("coverage_unverified" if priced is None else "unaccounted"), str(failure)
    if unpriced:
        models = [model for model, usage in record.get("by_model", {}).items() if usage.get("unpriced_results")]
        return "unaccounted", f"{unpriced} results had no usable price: {', '.join(models)}".rstrip(": ")
    return _anthropic_count_coverage(count, priced, unpriced)


def _anthropic_count_coverage(count, priced, unpriced):
    if unpriced:
        return "unaccounted", f"{unpriced} results had no usable price"
    if priced is None:
        return "coverage_unverified", "legacy cache lacks priced result count"
    if count > priced:
        return "unaccounted", f"{count} succeeded, {priced} priced results"
    if count == priced:
        return "verified", "succeeded count matches priced results"
    return "coverage_unverified", f"{count} succeeded, {priced} priced results"


def classify_anthropic_batch_coverage(batches, cache, failures, since=None, until=None):
    """Compare successful requests with priced results, preserving unknowns.

    Each batch is placed independently, so a malformed timestamp cannot erase
    the findings for other batches. Unplaceable batches block completeness.
    Running batches have no final succeeded count and remain in progress.
    Legacy per-model totals cannot establish how many results were priced.


    Owner decision, 2026-12-12: measured dollars remain counted when coverage
    cannot be verified. This function only classifies evidence; it prices nothing.
    """
    from .openai_batch_completeness import _openai_batch_outside_period

    result = {"verified": {}, "unaccounted": {}, "coverage_unverified": {}, "in_progress": {}, "unplaceable": {},
              "standing_gap": {"status": "evaluated", "provider": "anthropic",
                               "batch_ids": [], "reasons": {}, "cost": "UNKNOWN"}}
    listed = {batch["id"] for batch in batches}
    records = [(batch, True) for batch in batches]
    records.extend(({"id": bid, "created_at": record.get("created_at")}, False)
                   for bid, record in cache.items() if bid not in listed)
    for batch, present in records:
        bid = batch["id"]
        record = cache.get(bid) or {}
        if record.get("legacy_results_unavailable"):
            result["standing_gap"]["batch_ids"].append(bid)
            result["standing_gap"]["reasons"][bid] = record["legacy_results_unavailable"]
            continue
        try:
            placement = _anthropic_coverage_placement(batch)
        except ValueError as exc:
            result["unplaceable"][bid] = str(exc)
            continue
        category, reason = _anthropic_coverage_category(batch, cache.get(bid), failures.get(bid), present)
        outside = _openai_batch_outside_period(placement, since, until)
        if outside and category != "verified":
            result["standing_gap"]["batch_ids"].append(bid)
            result["standing_gap"]["reasons"][bid] = reason
        else:
            result[category][bid] = reason
    return result

def anthropic_result_has_usable_price(message, model):
    """Check coverage separately from the unchanged dollar calculation.

    Legacy pricing defaults a missing model and treats absent usage as zero. Those
    defaults must continue to drive dollars, but cannot establish coverage. A
    known rate and the original model and usage are required for the new count.
    """
    from spendguard.store.reference_data import route_model_price
    if not message.get("model") or not isinstance(message.get("usage"), dict) or not message["usage"]:
        return False
    try:
        rate = route_model_price(model)
        rate["batch_in"], rate["batch_out"]
    except (KeyError, TypeError, ValueError):
        return False
    return True
