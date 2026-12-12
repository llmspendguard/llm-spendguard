"""Summarize OpenAI batch completeness for an inclusive UTC period."""


class UnplaceableOpenAIBatches(ValueError):
    """Provider batches whose creation timestamps cannot be placed on a UTC day."""


def normalize_openai_batch_creation_times(batches):
    """Validate and normalize every creation time once, before period decisions."""
    import datetime
    import math

    normalized, problems = [], []
    for batch in batches:
        value = batch.get("created_at")
        try:
            if "created_at" not in batch:
                raise ValueError("missing")
            if value is None:
                raise ValueError("null")
            timestamp = float(value)
            if not math.isfinite(timestamp):
                raise ValueError("not finite")
            datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError) as exc:
            problems.append(f"batch {batch.get('id')!r} created_at {value!r}: {exc}")
            continue
        normalized.append({**batch, "created_at": timestamp})
    if problems:
        raise UnplaceableOpenAIBatches("unplaceable batch timestamps: " + "; ".join(problems))
    return normalized


def summarize_openai_batch_completeness(batches, since=None, until=None):
    """Keep outside-period unknown costs as a separate, never-priced standing gap."""
    from collections import Counter
    by_status = Counter(); total = counted = zero = 0; counted_usd = 0.0; unaccounted = []
    gap = dict(status="evaluated", count=0, earliest_day=None, latest_day=None,
               completed_requests=0, provider="openai", endpoints=set(), models=set(), reasons=set(), batch_ids=[], cost="UNKNOWN")
    # Every batch contributes to the inventory. Period dollars, however, include
    # only batches placed inside the requested interval. Unknown costs outside it
    # are retained separately and cannot be interpreted as zero-dollar usage.
    for b in batches:
        total += 1; by_status[b["status"]] += 1
        batch_counted, batch_usd, batch_zero = _summarize_openai_period_batch(b, since, until, unaccounted, gap)
        counted += batch_counted; counted_usd += batch_usd; zero += batch_zero
    gap["endpoints"] = sorted(value for value in gap["endpoints"] if value is not None)
    gap["models"] = sorted(value for value in gap["models"] if value is not None)
    gap["reasons"] = sorted(gap["reasons"])
    return dict(total=total, by_status=dict(by_status), counted=counted,
                counted_usd=round(counted_usd, 2), zero_cost=zero, unaccounted=unaccounted), gap


def _summarize_openai_period_batch(batch, since, until, unaccounted, gap):
    from ...store.reference_data import batch_cost
    from .reconcile_openai import day

    usage = batch.get("usage") or {}
    inputs, outputs = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
    placement = day(batch) if since is not None or until is not None else None
    outside = _openai_batch_outside_period(placement, since, until)
    if inputs or outputs:
        # Outside the period pricing establishes whether the batch belongs in the
        # standing gap; a known cost is deliberately excluded from period dollars.
        # Inside the period any pricing exception must propagate to the audit,
        # which reports the provider failure and refuses a completeness verdict.
        try:
            cost = batch_cost(batch["model"], inputs, outputs,
                              (usage.get("input_tokens_details") or {}).get("cached_tokens", 0))
        except Exception as exc:
            if not outside:
                raise
            _place_openai_unaccounted_batch(batch, placement, since, until, unaccounted, gap, str(exc))
            return 0, 0.0, 0
        return (0, 0.0, 0) if outside else (1, cost, 0)
    if (((batch.get("request_counts") or {}).get("completed", 0)) or 0) > 0:
        _place_openai_unaccounted_batch(batch, placement, since, until, unaccounted, gap, "no usable usage")
        return 0, 0.0, 0
    return 0, 0.0, 1


def _place_openai_unaccounted_batch(batch, placement, since, until, unaccounted, gap, reason):
    """Place an unknown batch inside the verdict or in the standing-gap aggregate."""
    if not _openai_batch_outside_period(placement, since, until):
        unaccounted.append(batch["id"])
        return
    # Preserve the dimensions of unknown costs so a reader can investigate them
    # without mistaking this aggregate for a priced reconciliation entry.
    gap["count"] += 1
    if "id" in batch:
        gap["batch_ids"].append(batch["id"])
    gap["completed_requests"] += (batch.get("request_counts") or {}).get("completed", 0) or 0
    gap["earliest_day"] = min(gap["earliest_day"] or placement, placement)
    gap["latest_day"] = max(gap["latest_day"] or placement, placement)
    gap["endpoints"].add(batch.get("endpoint"))
    gap["models"].add(batch.get("model"))
    gap["reasons"].add(reason or "pricing failed without a reason")


def _openai_batch_outside_period(placement, since, until):
    """An absent boundary is open; an absent placement cannot establish exclusion."""
    return placement is not None and ((since is not None and placement < since) or
                                      (until is not None and placement > until))


