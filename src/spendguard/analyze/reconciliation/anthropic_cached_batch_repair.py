"""Repair missing evidence on already-cached Anthropic batches."""

ANTHROPIC_CACHED_TOKEN_FIELDS = ("in", "out", "cread", "ccreate")


def _repair_cached_anthropic_counts(k, batch, record, since, failures, download, parse):
    """Recover counts only for eligible in-period batches with matching cached tokens.

    Refuse if the period is unspecified, counts already exist, the batch has not
    ended, its results URL or valid placement is absent, or it is outside the
    period. Refuse and record a failure if download or parsing fails, or if the
    model sets or any token field present in the cached entry differ.
    """
    if (since is None or "coverage_priced_results" in record
            or batch.get("processing_status") != "ended" or not batch.get("results_url")):
        return False
    from .anthropic_coverage_evidence import _anthropic_coverage_placement
    from .openai_batch_completeness import _openai_batch_outside_period
    try:
        placement = _anthropic_coverage_placement(batch)
    except ValueError:
        return False
    if _openai_batch_outside_period(placement, since, None):
        return False
    try:
        lines = download(batch["results_url"], k).splitlines()
        _, fresh_models, usable, priced = parse(lines)
        cached_models = record.get("by_model", {})
        if (fresh_models.keys() != cached_models.keys() or any(
                fresh_models[model].get(field, 0) != usage[field]
                for model, usage in cached_models.items()
                for field in ANTHROPIC_CACHED_TOKEN_FIELDS if field in usage)):
            failures[batch["id"]] = "re-read does not match the cached tokens"
            return False
        record.update(priced_results=priced, coverage_priced_results=usable,
                      unpriced_results=priced - usable)
        return True
    except Exception as exc:
        failures[batch["id"]] = f"legacy results re-read failed: {exc}"
        return False


def repair_cached_anthropic_batch(k, batch, record, since, failures, timestamp_contract, download, parse):
    """Fill missing coverage counts and creation instant without replacing existing values."""
    changed = _repair_cached_anthropic_counts(k, batch, record, since, failures, download, parse)
    key = timestamp_contract.CALL_CREATION_INSTANT_CACHE_KEY
    if not record.get(key) and batch.get("created_at"):
        record[key] = timestamp_contract.canonicalize_call_creation_instant(batch["created_at"])
        changed = True
    return changed
