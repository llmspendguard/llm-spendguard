"""Provenance-required catalog mutations through the model catalog gateway."""
import copy
import datetime
import math
import sys

from . import model_catalog
from .catalog_seed_rendering import (
    BATCH_ALL_RATE_FIELDS, BATCH_STATE_NOT_STATED, BATCH_STATE_PUBLISHED,
    catalog_unsupported_model_fields,
)

CATALOG_AUTHOR_LOCK_SUFFIX = ".price-author.lock"
CATALOG_AUTHOR_BACKUP_SUFFIX = "~"
CATALOG_AUTHOR_STAGE_SUFFIX = ".price-author.tmp"
CATALOG_AUTHOR_ENCODING = "utf-8"
CATALOG_AUTHOR_JSON_INDENT = 2
CATALOG_AUTHOR_MIN_RATE = 0
CATALOG_LOCAL_AUTHOR_IDS_KEY = "_local_price_authors"
CATALOG_PRICE_RATE_FIELDS = ("in_", "out", "cached_in", "batch_in", "batch_out", "batch_cached_in")
CATALOG_SYNC_AUTHOR_REASON = "refresh server catalog records while retaining local authorship"
CATALOG_RATE_NOT_OFFERED = "not-offered"


def _catalog_authoring_rate(value, field):
    """Parse an explicitly supplied nonnegative finite per-million rate."""
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a finite nonnegative rate")
    try:
        rate = float(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{field} must be a finite nonnegative rate") from exc
    if not math.isfinite(rate) or rate < CATALOG_AUTHOR_MIN_RATE:
        raise ValueError(f"{field} must be a finite nonnegative rate")
    return rate


def _catalog_price_updates_for_verified_rate(record, current_price, price, verified):
    """Build the record update for a verified rate without mutating its history."""
    rates_changed = current_price is not None and any(
        current_price.get(field) != price.get(field) for field in CATALOG_PRICE_RATE_FIELDS)
    if rates_changed:
        current_start = current_price.get("valid_from")
        if not current_start or verified <= current_start:
            raise ValueError("a changed price verified date must be after the current interval start")
        intervals = [dict(interval) for interval in record.get("price_intervals", [])]
        if not intervals and record.get("price"):
            legacy = dict(current_price)
            legacy["valid_until"] = verified
            intervals.append(legacy)
        else:
            open_intervals = [interval for interval in intervals if interval.get("valid_until") is None]
            if len(open_intervals) != 1:
                raise ValueError("catalog price history must have exactly one open interval")
            open_intervals[0]["valid_until"] = verified
        intervals.append(price)
        record.pop("price", None)
        return {"price_intervals": intervals}
    if record.get("price_intervals"):
        intervals = [dict(interval) for interval in record["price_intervals"]]
        open_intervals = [interval for interval in intervals if interval.get("valid_until") is None]
        if len(open_intervals) != 1:
            raise ValueError("catalog price history must have exactly one open interval")
        open_intervals[0].update(price)
        return {"price_intervals": intervals}
    return {"price": price}


def _build_catalog_authored_price_card(current_price, supplied, rates, source, verified, declared):
    """Keep sourced current rates only while the input and output prices agree."""
    # A matching base price permits unchanged optional classes to carry forward.
    # When the base changes, an old discount is no longer evidence of its price.
    changed_base = bool(current_price and any(
        current_price.get(key) != rates.get(key) for key in ("in_", "out")))
    missing = [key for key in model_catalog.CATALOG_OPTIONAL_RATE_CLASSES
               if current_price and current_price.get(key) is not None and supplied.get(key) is None]
    if changed_base and missing:
        guidance = ", ".join(f"{key}: --{key.replace('_', '-')} RATE or not-offered"
                             for key in missing)
        raise ValueError(f"changed input/output omits known rate classes; supply or declare not offered: {guidance}")
    # The resolved card includes values recovered from earlier sourced cards.
    # Those values belong to the reader, not to this newly authored price fact.
    # Keep their provenance available for comparison before removing them.
    raw_current = dict(current_price or {})
    provenance = raw_current.pop(model_catalog.CATALOG_PRICE_FIELD_PROVENANCE_FIELD, {})
    for field, origin in provenance.items():
        if (origin.get("source"), origin.get("verified")) != (raw_current.get("source"), raw_current.get("verified")):
            raw_current.pop(field, None)
    price = {} if changed_base else dict(raw_current)
    for key in declared:
        price.pop(key, None)
    # Record a negative declaration so lower catalog layers cannot restore
    # a rate the author explicitly said this new card does not offer.
    if declared:
        price[model_catalog.CATALOG_PRICE_NOT_OFFERED_FIELD] = sorted(declared)
    else:
        price.pop(model_catalog.CATALOG_PRICE_NOT_OFFERED_FIELD, None)
    price.update(rates)
    price.update(source=source.strip(), verified=verified)
    prior_bases = raw_current.get("batch_state", {}).get("rates", {}) if not changed_base else {}
    bases = {field: basis for field, basis in prior_bases.items()
             if price.get(field) == raw_current.get(field) and price.get(field) is not None}
    batch_fields = {field for field in BATCH_ALL_RATE_FIELDS if price.get(field) is not None}
    if batch_fields - bases.keys():
        raise ValueError("new Batch rates require a printed cell or stated discount basis")
    price["batch_state"] = {"state": BATCH_STATE_PUBLISHED if batch_fields else BATCH_STATE_NOT_STATED,
                            "source": source.strip(), "verified": verified, "rates": bases}
    price.pop("valid_until", None)
    price["valid_from"] = verified
    return price, raw_current, missing


def set_catalog_model_price(model, *, input, output, cached=None, batch_input=None,
                            batch_output=None, batch_cached_input=None, provider=None, source, verified):
    """Write one price to the configured local layer, retaining compatible known fields.

New records require an explicit provider. Missing optional rates remain unknown;
no cache or batch discount is invented. Dates and provenance are mandatory even
for updates. Changed base prices require decisions for every known rate class.
Corrupt/missing catalogs and failed snapshots fail closed.
    """
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model is required")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("source is required (provider pricing URL or invoice)")
    try:
        verified_date = datetime.date.fromisoformat(verified)
    except (TypeError, ValueError) as exc:
        raise ValueError("verified is required as a YYYY-MM-DD date") from exc
    today = datetime.datetime.now(datetime.timezone.utc).date()
    if verified_date.isoformat() != verified or verified_date > today:
        raise ValueError("verified must be a non-future YYYY-MM-DD date")
    supplied = {"in_": input, "out": output, "cached_in": cached,
                "batch_in": batch_input, "batch_out": batch_output,
                "batch_cached_in": batch_cached_input}
    # Only optional rates accept the negative declaration; base prices must
    # remain measured, nonnegative amounts with explicit source evidence.
    rates = {key: _catalog_authoring_rate(value, key)
             for key, value in supplied.items() if value is not None and value != CATALOG_RATE_NOT_OFFERED}
    if input is None or output is None or input == CATALOG_RATE_NOT_OFFERED or output == CATALOG_RATE_NOT_OFFERED:
        raise ValueError("input and output rates are required")
    authored_price_result = {}
    not_offered_rate_classes = {}
    declared = {key for key, value in supplied.items() if value == CATALOG_RATE_NOT_OFFERED}

    def _apply_verified_catalog_price(document, snapshot):
        records = document.setdefault("models", {})
        if not isinstance(records, dict):
            raise ValueError("catalog models must be an object")
        existing = model_catalog.catalog_record_from_snapshot(model, snapshot)
        canonical = existing["id"] if existing else model.strip()
        not_offered_rate_classes[canonical] = declared
        record = records.get(canonical)
        # Mutate a detached effective record so the decision sees the floor
        # and the current overlay through the same reader as pricing uses.
        if existing is not None:
            record = copy.deepcopy(existing)
            records[canonical] = record
        if record is None:
            if not isinstance(provider, str) or not provider.strip():
                raise ValueError("provider is required for a new catalog model")
            record = {"id": canonical, "provider": provider.strip(), "aliases": []}
            records[canonical] = record
        elif provider is not None and provider != record.get("provider"):
            raise ValueError("provider does not match the authored catalog record")
        current_price = model_catalog.price_for_date_from_record(existing or record)
        price, raw_current, missing = _build_catalog_authored_price_card(
            current_price, supplied, rates, source, verified, declared)
        updates = _catalog_price_updates_for_verified_rate(record, raw_current or None, price, verified)
        record.pop("price_error", None)
        model_catalog.merge_row_updates(record, updates, today=today)
        local_authors = _catalog_local_author_ids(document)
        document[CATALOG_LOCAL_AUTHOR_IDS_KEY] = sorted(local_authors | {canonical})
        authored_price_result.update({**price, "_source": price["source"], "_verified": verified,
                                      "provider": record["provider"], "_kept_rate_classes": missing,
                                      "batch_notice": ("Batch rate not stated in the supplied price source"
                                                       if price["batch_state"]["state"] == BATCH_STATE_NOT_STATED else None)})

    destination = model_catalog.author_catalog_records(
        _apply_verified_catalog_price, reason=source.strip(),
        not_offered_rate_classes=not_offered_rate_classes)
    return destination, authored_price_result


def _catalog_local_author_ids(document):
    """Validate the explicit ownership metadata; malformed ownership cannot permit overwrites."""
    identifiers = document.get(CATALOG_LOCAL_AUTHOR_IDS_KEY, [])
    if not isinstance(identifiers, list) or any(not isinstance(item, str) for item in identifiers):
        raise ValueError("GAP catalog_author_ownership_corrupt: local author IDs must be strings")
    return set(identifiers)


_catalog_update_json_provider = None


def set_catalog_update_json_provider(provider):
    """Retain the legacy rewriter injection contract for compatibility.

Catalog writes use model_catalog.author_catalog_records; this hook remains for
consumers that resolve the historical provider independently.
    """
    global _catalog_update_json_provider
    _catalog_update_json_provider = provider


def _resolve_catalog_update_json():
    """Resolve the compatibility rewriter provider, failing loudly when unset."""
    if _catalog_update_json_provider is None:
        raise RuntimeError(
            "catalog_price_authoring update-json provider is not set; import spendguard (or "
            "spendguard.store.reference_data.pricing) so the catalog rewriter is wired before writing the catalog "
            "layer.")
    return _catalog_update_json_provider


def _catalog_omit_unknown_sync_values(value):
    """Drop null object properties recursively; an absent bound is still an open interval."""
    if isinstance(value, dict):
        return {key: _catalog_omit_unknown_sync_values(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_catalog_omit_unknown_sync_values(item) for item in value]
    return value


def merge_synced_catalog_layer(models):
    """Refresh server records through the gateway, preserving local authored records."""
    accepted, skipped = [], []

    def _apply_synced_catalog_records(document, snapshot):
        records = document.setdefault("models", {})
        if not isinstance(records, dict):
            raise ValueError("GAP catalog_layer_models_corrupt: models must be an object")
        local_authors = _catalog_local_author_ids(document)
        if not local_authors.issubset(records):
            raise ValueError("GAP catalog_author_ownership_corrupt: an owned record is missing")
        for identifier, record in models.items():
            problem = catalog_unsupported_model_fields(identifier, record, "curated server response")
            if problem:
                print(f"  curated overlay skipped: {problem}", file=sys.stderr)
                skipped.append(identifier)
                continue
            # Local ownership covers the whole stored record, including
            # declarations, provenance, null fields, and its authored as_of.
            if identifier in local_authors:
                accepted.append(identifier)
                continue
            previous = records.get(identifier, snapshot.get(identifier, {}))
            # Null is an unknown model field, not a sourced retraction. Never let
            # an unknown incoming fact replace one already known by the writer.
            known_record = _catalog_omit_unknown_sync_values(record)
            merged = model_catalog.merge_curated_sourced_facts(previous, known_record, identifier)
            merged = _catalog_omit_unknown_sync_values(merged)
            if previous != merged and (previous or record.get("as_of")):
                merged["as_of"] = record.get("as_of") or datetime.datetime.now(datetime.timezone.utc).date().isoformat()
            records[identifier] = merged
            if previous != merged or identifier not in snapshot:
                accepted.append(identifier)
        model_catalog.isolate_unrenderable_catalog_records(
            document, skipped, CATALOG_LOCAL_AUTHOR_IDS_KEY, local_authors)

    model_catalog.author_catalog_records(_apply_synced_catalog_records, reason=CATALOG_SYNC_AUTHOR_REASON)
    return model_catalog.CatalogOverlaySyncCount(len(set(accepted) - set(skipped)), len(set(skipped)))


def sync_provisional_served_catalog_layer():
    """Refresh missing served rows using only the cached vendor list and downloaded price table."""
    from .catalog import _load_catalog
    from . import reference_data_accessors

    data = _load_catalog() or {}
    table = reference_data_accessors.resolve_pricing_breadth_snapshot()
    if not data.get("models") or not table:
        return {"skipped": "served list or price table unavailable"}
    added = model_catalog.merge_provisional_served_catalog_records(data["models"], table, _catalog_local_author_ids)
    return {"added": len(added), "models": added}
