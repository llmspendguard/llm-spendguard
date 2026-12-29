"""Import sourced vendor facts through the catalog's atomic seed authoring gateway.

The input is a reviewed facts JSON document; this script does no network or model calls.
"""

import argparse
import copy
import datetime
import json
import re
from pathlib import Path

from spendguard.store.reference_data import model_catalog


FACT_PRICE_KEYS = {
    "input": "in_", "output": "out", "cached_input": "cached_in",
    "cache_write_5m": "cache_write", "cache_write_30m": "cache_write",
    "cache_write_1h": "cache_write_1h", "cache_write_12h": "cache_write_12h",
    "batch_input": "batch_in", "batch_output": "batch_out",
    "batch_cached_input": "batch_cached_in",
    "batch_cache_write_30m": "batch_cache_write",
    "batch_cache_write_1h": "batch_cache_write_1h",
    "batch_cache_write_12h": "batch_cache_write_12h",
}
FACT_DURATION_RATE_KEYS = {"30m": "cache_write", "12h": "cache_write_12h"}
FACT_REVIEWED_RATE_ALIASES = {
    "explicit_cache_read": "cached_in",
    "explicit_cache_creation": "cache_write",
    "non_thinking_output": "out",
    "batch_non_thinking_output": "batch_out",
}
FACT_PRICEABLE_KINDS = frozenset(("chat", "agent", "embedding", "moderation"))
FACT_TOKEN_INPUT_ONLY_KINDS = frozenset(("embedding", "moderation", "rerank"))
TOKENS_PER_THOUSAND = 1000


def catalog_fact_source(url, component):
    if isinstance(url, dict):
        documented_keys = {
            "pricing": ("pricing", "prices", "prices_and_long_context",
                        "input,output,cached_input", "input,output"),
            "model": ("model", "specs", "context_window", "context_window,status",
                      "context_window_and_reasoning_efforts"),
            "status": ("status", "context_window,status", "model"),
        }
        return next((url[key] for key in documented_keys[component] if key in url),
                    next(iter(url.values())))
    if isinstance(url, list):
        return url[0]
    return url


def catalog_fact_number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def catalog_fact_positive_integer(value):
    if isinstance(value, dict):
        value = value.get("tokens")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def catalog_fact_declared_rate_fields(fact):
    """Project every numeric token rate in the reviewed source's declared shapes."""
    rates = {}
    for source_key, destination in FACT_PRICE_KEYS.items():
        rate = catalog_fact_number(fact.get(source_key))
        if rate is not None:
            if destination in rates and rates[destination] != rate:
                raise ValueError(f"Conflicting source rates for {destination}")
            rates[destination] = rate
    duration_rates = fact.get("cache_write_rates") or {}
    for duration, destination in FACT_DURATION_RATE_KEYS.items():
        rate = catalog_fact_number(duration_rates.get(duration))
        if rate is not None:
            if destination in rates and rates[destination] != rate:
                raise ValueError(f"Conflicting source rates for {destination}")
            rates[destination] = rate
    return rates


def catalog_assert_declared_rates_reached_card(identifier, declared, actual, scope):
    """Fail the import before authoring when a source rate disappears."""
    missing = [(field, rate, (actual or {}).get(field))
               for field, rate in declared.items() if (actual or {}).get(field) != rate]
    if missing:
        raise ValueError(f"{identifier}: {scope} source prices not in catalogue: {missing}")


def catalog_reviewed_price_dict_rates(published):
    """Project the catalogue-compatible rates in a reviewed price comparison."""
    rates = catalog_fact_declared_rate_fields(published)
    for source_key, destination in FACT_REVIEWED_RATE_ALIASES.items():
        rate = catalog_fact_number(published.get(source_key))
        if rate is not None:
            rates[destination] = rate
    if "cached_in" not in rates:
        rate = catalog_fact_number(published.get("implicit_cached_input"))
        if rate is not None:
            rates["cached_in"] = rate
    return rates


def catalog_fact_price_card(fact, verified, inclusive_tiers):
    kind = fact.get("kind")
    source = catalog_fact_source(fact.get("url"), "pricing")
    input_rate = catalog_fact_number(fact.get("input"))
    output_rate = catalog_fact_number(fact.get("output"))
    if (kind in FACT_TOKEN_INPUT_ONLY_KINDS or fact.get("input_only") is True) and input_rate is not None:
        output_rate = 0
    if input_rate is None or output_rate is None or not source:
        return None
    card = {"in_": input_rate, "out": output_rate, "source": source,
            "verified": verified}
    card.update(catalog_fact_declared_rate_fields(fact))
    if catalog_fact_number((fact.get("cache_write_rates") or {}).get("30m")) is not None:
        card["cache_write_duration"] = "30m"
    card["not_offered_rate_classes"] = sorted(
        rate_class for rate_class in model_catalog.CATALOG_OPTIONAL_RATE_CLASSES
        if rate_class not in card)
    long_fact = fact.get("long_context")
    if isinstance(long_fact, dict):
        long_rates = catalog_fact_declared_rate_fields(long_fact)
        threshold = next((catalog_fact_positive_integer(long_fact.get(key)) for key in
                          ("threshold_prompt_tokens", "threshold_input_tokens_exclusive",
                           "threshold_input_tokens", "threshold_tokens")
                          if catalog_fact_positive_integer(long_fact.get(key))), None)
        if threshold and long_rates:
            card["long_prompt"] = {
                "threshold_prompt_tokens": threshold,
                "counts": "input_and_cache_creation", "rates": long_rates,
                "source": source, "verified": verified,
            }
            if fact["id"] in inclusive_tiers:
                card["long_prompt"]["threshold_inclusive"] = True
    return card


def catalog_record_from_fact(fact, provider, verified, inclusive_tiers):
    identifier = fact["id"]
    source = catalog_fact_source(fact.get("url"), "model")
    kind = fact.get("kind") or "other"
    context = catalog_fact_positive_integer(fact.get("max_input"))
    output = catalog_fact_positive_integer(fact.get("max_output"))
    if context is None:
        context = catalog_fact_positive_integer(fact.get("context_window"))
    price = catalog_fact_price_card(fact, verified, inclusive_tiers)
    capabilities = {"mode": kind, "aliases_exempt_reason":
                    f"No distinct alias is documented at {source}."}
    if source:
        capabilities["vendor_model_source"] = source
    other_units = fact.get("other_units")
    if other_units:
        capabilities["unit_not_stored"] = {
            "rates": other_units,
            "source": catalog_fact_source(fact.get("url"), "pricing"),
            "verified": verified,
        }
    if price is None and catalog_fact_number(fact.get("input")) is not None:
        capabilities["token_rates_not_stored"] = {
            "input_per_million_tokens": fact["input"],
            "source": catalog_fact_source(fact.get("url"), "pricing"),
            "verified": verified,
        }
    if fact.get("time_of_day_rates"):
        capabilities["time_of_day_rate_not_stored"] = {
            "rates": fact["time_of_day_rates"],
            "source": catalog_fact_source(fact.get("url"), "pricing"),
            "verified": verified,
        }
    if context is None:
        capabilities["context_window_exempt_reason"] = (
            f"The vendor model page does not state a numeric input window: {source}")
    if kind == "chat" and price and (price.get("batch_in") is None or
                                       price.get("batch_out") is None):
        capabilities["batch_api_exempt_reason"] = (
            f"The vendor page does not state both Batch API token rates: {source}; verified {verified}")
    if fact.get("reasoning_efforts"):
        capabilities["reasoning_efforts"] = fact["reasoning_efforts"]
    vendor_status = fact.get("status")
    if isinstance(vendor_status, (str, dict)):
        capabilities["vendor_status"] = (
            vendor_status.get("state") if isinstance(vendor_status, dict) else vendor_status)
        capabilities["vendor_status_source"] = catalog_fact_source(fact.get("url"), "status")
        if isinstance(vendor_status, dict):
            if vendor_status.get("shutdown_date"):
                capabilities["shutdown_date"] = vendor_status["shutdown_date"]
            if vendor_status.get("named_successor"):
                capabilities["vendor_successor_id"] = vendor_status["named_successor"]
    record = {"id": identifier, "provider": provider, "aliases": [],
              "retired_alias_of": None, "metered_id": identifier,
              "lane_spellings": {}, "as_of": verified,
              "capabilities": capabilities,
              "price": price, "price_error": None if price else (
                  f"No official token price was established as of {verified}; source: {source}; "
                  f"reviewed gaps: {fact.get('gaps')}") if kind in FACT_PRICEABLE_KINDS else
              f"The stated billing unit or rate is not representable by the token price card: {source}",
              "reasoning": {"floor": None, "effort_ok": bool(fact.get("reasoning_efforts")),
                            "reasoning_floor": None, "reasons_by_default": False,
                            "tokens_param": "max_tokens", "style":
                            "param" if fact.get("reasoning_efforts") else "none"},
              "vision": False}
    if context is not None:
        record["context_window"] = {"value": context, "source": source,
                                    "verified": verified}
    if output is not None:
        record["output_ceiling"] = {"value": output, "source": source}
    if kind == "chat" and output is None:
        capabilities["output_ceiling_exempt_reason"] = (
            f"The vendor model page does not state a numeric output ceiling: {source}")
    if price is None and kind not in FACT_PRICEABLE_KINDS:
        record["billing_exempt_reason"] = (
            f"The model's billed unit cannot be represented in the token-only catalog: {source}")
    return record


def merge_catalog_fact_record(existing, incoming, verified):
    merged = copy.deepcopy(existing)
    for key, value in incoming["capabilities"].items():
        if key == "mode" and value != "other":
            merged.setdefault("capabilities", {})[key] = value
        elif key.startswith("vendor_status") or key in ("shutdown_date", "vendor_successor_id"):
            merged.setdefault("capabilities", {})[key] = value
        elif key not in merged.get("capabilities", {}):
            merged.setdefault("capabilities", {})[key] = value
    if incoming["reasoning"]["effort_ok"]:
        merged["reasoning"] = incoming["reasoning"]
    for key in ("context_window", "output_ceiling"):
        value = incoming.get(key, {}).get("value")
        if value is not None:
            merged[key] = incoming[key]
        elif key == "output_ceiling" and merged.get("capabilities", {}).get("mode") in ("embedding", "rerank"):
            merged[key] = {"value": None, "source": None}
        elif (merged.get(key) or {}).get("value") is None:
            merged.pop(key, None)
    old_price, new_price = existing.get("price"), incoming.get("price")
    if new_price and old_price:
        old_rates = {key: old_price.get(key) for key in FACT_PRICE_KEYS.values()}
        new_rates = {key: new_price.get(key) for key in FACT_PRICE_KEYS.values()}
        if old_rates != new_rates:
            # A prior catalog value is not evidence that the vendor once charged it.
            # Historical intervals require a separately documented effective date.
            merged["price"] = {**old_price, **new_price}
        else:
            merged["price"] = {**old_price, **new_price}
    elif new_price:
        merged["price"] = new_price
        merged["price_error"] = None
    elif old_price is None:
        merged["price_error"] = incoming["price_error"]
    if new_price:
        merged.pop("billing_exempt_reason", None)
    if new_price and "long_prompt" in new_price:
        merged["price"]["long_prompt"] = new_price["long_prompt"]
    merged["as_of"] = verified
    return merged


def catalog_fact_dated_price_intervals(fact, card, verified):
    """Keep explicitly dated vendor rates in the catalog's existing interval contract."""
    future = fact.get("future_price")
    if not future or card is None:
        return None
    effective = future["valid_from"]
    if datetime.date.fromisoformat(effective) <= datetime.date.fromisoformat(verified):
        raise ValueError(f"{fact['id']}: future rate must follow verification date")
    source = catalog_fact_source(fact.get("url"), "pricing")
    future_rates = catalog_fact_declared_rate_fields(future)
    if not {"in_", "out"} <= future_rates.keys():
        raise ValueError(f"{fact['id']}: future rate lacks input or output")
    current = {**card, "valid_from": verified, "valid_until": effective}
    upcoming = {**card, **future_rates, "source": source, "verified": verified,
                "valid_from": effective, "valid_until": None}
    return [current, upcoming]


def apply_reviewed_catalog_difference(record, difference, records, verified, inclusive_tiers):
    """Apply a sourced, structured fact without interpreting prose as a rate."""
    field, value = difference["field"], difference.get("page")
    source = difference["url"]
    if field.startswith("price."):
        rate_key = field.partition(".")[2]
        if value is None:
            if record.get("price"):
                if rate_key == "out" and record.get("capabilities", {}).get("mode") \
                        in FACT_TOKEN_INPUT_ONLY_KINDS:
                    record["price"]["out"] = 0
                else:
                    record["price"].pop(rate_key, None)
                    if rate_key in model_catalog.CATALOG_OPTIONAL_RATE_CLASSES:
                        excluded = record["price"].setdefault("not_offered_rate_classes", [])
                        if rate_key not in excluded:
                            excluded.append(rate_key)
        elif catalog_fact_number(value) is not None:
            if record.get("price") is None:
                record["price"] = {}
            card = record["price"]
            card[rate_key] = value
            if rate_key in card.get("not_offered_rate_classes", ()):
                card["not_offered_rate_classes"].remove(rate_key)
            card["source"] = source
            card["verified"] = verified
            record["price_error"] = None
        return
    is_output_rate = (field == "output" and record.get("price") and
                      difference.get("ours") == record["price"].get("out"))
    if field in ("input", "cached_input", "batch_input", "batch_output") or is_output_rate:
        card = record.get("price")
        if card is None:
            return
        if value is None:
            card.pop(FACT_PRICE_KEYS[field], None)
            excluded = card.setdefault("not_offered_rate_classes", [])
            if FACT_PRICE_KEYS[field] not in excluded:
                excluded.append(FACT_PRICE_KEYS[field])
        elif catalog_fact_number(value) is not None:
            card[FACT_PRICE_KEYS[field]] = value
            if FACT_PRICE_KEYS[field] in card.get("not_offered_rate_classes", ()):
                card["not_offered_rate_classes"].remove(FACT_PRICE_KEYS[field])
            card["source"] = source
            card["verified"] = verified
        return
    if field == "cache_write_duration" and isinstance(value, str):
        record["price"]["cache_write_duration"] = value
        record["price"]["source"] = source
        record["price"]["verified"] = verified
        return
    if field == "long_prompt_multipliers" and isinstance(value, dict):
        card = record.get("price")
        if card is None:
            return
        multipliers = value["multipliers"]
        long_rates = {rate_field: rate * multipliers[rate_field]
                      for rate_field, rate in card.items()
                      if rate_field in multipliers and catalog_fact_number(rate) is not None}
        card["long_prompt"] = {
            "threshold_prompt_tokens": value["threshold_prompt_tokens"],
            "counts": "input_and_cache_creation", "rates": long_rates,
            "source": source, "verified": verified,
        }
        return
    if field == "long_context" and isinstance(value, dict):
        card = record.get("price")
        if card is None:
            return
        tier = catalog_fact_price_card({"id": record["id"], "kind": "chat", "url": source,
                                        "input": card["in_"], "output": card["out"],
                                        "long_context": value}, verified, inclusive_tiers)
        if tier and tier.get("long_prompt"):
            previous_rates = (card.get("long_prompt") or {}).get("rates") or {}
            tier["long_prompt"]["rates"] = {**previous_rates, **tier["long_prompt"]["rates"]}
            unavailable = value.get("unavailable_rate_classes") or []
            if unavailable:
                tier["long_prompt"]["not_offered_rate_classes"] = unavailable
                for rate_class in unavailable:
                    tier["long_prompt"]["rates"].pop(rate_class, None)
            card["long_prompt"] = tier["long_prompt"]
        return
    if field in ("context", "max_input") and catalog_fact_positive_integer(value):
        record["context_window"] = {"value": value, "source": source, "verified": verified}
    elif field in ("output", "max_output") and catalog_fact_positive_integer(value):
        record["output_ceiling"] = {"value": value, "source": source}
    elif field in ("output", "max_output") and value is None and not is_output_rate:
        record.pop("output_ceiling", None)
        record.setdefault("capabilities", {})["output_ceiling_exempt_reason"] = (
            f"The vendor model pages state no numeric output ceiling: {source}")
    elif field == "reasoning_efforts" and isinstance(value, list):
        record.setdefault("capabilities", {})["reasoning_efforts"] = value
    elif field == "provider_base" and isinstance(value, bool):
        record["provider_base"] = value
    elif field == "status" and isinstance(value, dict):
        status = record.setdefault("capabilities", {})
        status["vendor_status"] = value["state"]
        status["vendor_status_source"] = source
        shutdown = value.get("shutdown_date")
        if "shutdown_date" in value:
            if shutdown:
                status["shutdown_date"] = shutdown
            else:
                status.pop("shutdown_date", None)
        successor = value.get("successor")
        if isinstance(successor, str):
            status["vendor_successor_id"] = successor
            if successor in records and shutdown and shutdown <= verified:
                record["successor"] = {"id": successor, "decided": verified, "basis": source}
    elif field == "status" and isinstance(value, str):
        status = record.setdefault("capabilities", {})
        status["vendor_status"] = value
        status["vendor_status_source"] = source
    elif field == "same_as" and isinstance(value, str) and value in records:
        target_aliases = records[value].setdefault("aliases", [])
        if record["id"] not in target_aliases:
            target_aliases.append(record["id"])
        if record.get("provider_base"):
            records[value]["provider_base"] = True
        record["retired_alias_of"] = value
        record["metered_id"] = value
        record.pop("provider_base", None)
        record.pop("successor", None)
        record["price"] = None
        record["price_error"] = None
    elif field == "price" and isinstance(value, dict):
        published = value.get("peak") or value.get("international") or value.get("international_through_256k") or value
        if not isinstance(published, dict):
            return
        card = record.get("price")
        if card is None:
            return
        for source_key, destination in FACT_PRICE_KEYS.items():
            rate = catalog_fact_number(published.get(source_key))
            if rate is not None:
                card[destination] = rate
                if destination in card.get("not_offered_rate_classes", ()):
                    card["not_offered_rate_classes"].remove(destination)
        if "explicit_cache_read" in published:
            card["cached_in"] = published["explicit_cache_read"]
        elif "implicit_cached_input" in published:
            card["cached_in"] = published["implicit_cached_input"]
        if "explicit_cache_creation" in published:
            card["cache_write"] = published["explicit_cache_creation"]
        if "non_thinking_output" in published:
            card["out"] = published["non_thinking_output"]
        if "batch_non_thinking_output" in published:
            card["batch_out"] = published["batch_non_thinking_output"]
        for source_key, destination in FACT_PRICE_KEYS.items():
            if source_key in value and value[source_key] is None:
                if destination == "out" and record.get("capabilities", {}).get("mode") \
                        in FACT_TOKEN_INPUT_ONLY_KINDS:
                    card[destination] = 0
                else:
                    card.pop(destination, None)
        tier_key = next((key for key in value if re.search(r"above_\d+k", key)), None)
        long_rates = value.get(tier_key) if tier_key else None
        if isinstance(long_rates, dict):
            threshold = int(re.search(r"above_(\d+)k", tier_key).group(1)) * TOKENS_PER_THOUSAND
            tier = {"input": long_rates.get("input"),
                    "output": long_rates.get("non_thinking_output"),
                    "cached_input": long_rates.get("explicit_cache_read"),
                    "cache_write_5m": long_rates.get("explicit_cache_creation"),
                    "batch_input": long_rates.get("batch_input"),
                    "batch_output": long_rates.get("batch_non_thinking_output")}
            parsed = catalog_fact_price_card({"id": record["id"], "kind": "chat", "url": source,
                                              "input": card["in_"], "output": card["out"],
                                              "long_context": {"threshold_prompt_tokens": threshold,
                                                               **tier}}, verified, set())
            card["long_prompt"] = parsed["long_prompt"]
        card["source"] = source
        card["verified"] = verified
        record["price_error"] = None
    record["as_of"] = verified


def load_catalog_official_facts(facts_path, verified, exclusions, inclusive_tiers,
                                served_successors, supplement_path=None, drops=()):
    facts = json.loads(Path(facts_path).read_text())
    sourced_aliases = []
    if supplement_path:
        supplement = json.loads(Path(supplement_path).read_text())
        for group, payload in supplement.items():
            facts.setdefault(group, {}).setdefault("differences", []).extend(payload.get("differences", []))
            sourced_aliases.extend(payload.get("aliases", []))
    datetime.date.fromisoformat(verified)
    additions, updates, aliases = [], [], []
    not_offered = {}
    for payload in facts.values():
        for difference in payload.get("differences", []):
            identifier = difference.get("id")
            field = difference.get("field", "")
            value = difference.get("page")
            if field.startswith("price.") and value is None:
                not_offered.setdefault(identifier, set()).add(field.partition(".")[2])
            elif field in FACT_PRICE_KEYS and value is None:
                not_offered.setdefault(identifier, set()).add(FACT_PRICE_KEYS[field])
            elif field == "price" and isinstance(value, dict):
                for rate_field in FACT_PRICE_KEYS:
                    if rate_field in value and value[rate_field] is None:
                        not_offered.setdefault(identifier, set()).add(FACT_PRICE_KEYS[rate_field])

    def mutate(document, snapshot):
        records = document["models"]
        for identifier in drops:
            if identifier not in exclusions:
                raise ValueError(f"Dropped record must also be excluded from import: {identifier}")
            records.pop(identifier, None)
        for group, payload in facts.items():
            provider = group.partition("-")[0]
            for fact in payload.get("models", []):
                identifier = fact["id"]
                if identifier in exclusions:
                    continue
                if not catalog_fact_source(fact.get("url"), "model"):
                    continue
                canonical = fact.get("same_as")
                if canonical:
                    target = records.get(canonical)
                    if target is None:
                        continue
                    if identifier not in target.get("aliases", []):
                        target.setdefault("aliases", []).append(identifier)
                        aliases.append(identifier)
                    continue
                incoming = catalog_record_from_fact(fact, provider, verified,
                                                    inclusive_tiers)
                if identifier in records:
                    records[identifier] = merge_catalog_fact_record(records[identifier], incoming, verified)
                    updates.append(identifier)
                else:
                    records[identifier] = incoming
                    additions.append(identifier)
                dated = catalog_fact_dated_price_intervals(
                    fact, records[identifier].get("price"), verified)
                if dated:
                    records[identifier]["price_intervals"] = dated
                declared = catalog_fact_declared_rate_fields(fact)
                if incoming.get("price") is not None:
                    catalog_assert_declared_rates_reached_card(
                        identifier, declared, records[identifier].get("price"), "base")
                long_fact = fact.get("long_context")
                if isinstance(long_fact, dict) and incoming.get("price") is not None:
                    long_declared = catalog_fact_declared_rate_fields(long_fact)
                    long_actual = ((records[identifier].get("price") or {}).get("long_prompt") or {}).get("rates")
                    catalog_assert_declared_rates_reached_card(
                        identifier, long_declared, long_actual, "long prompt")
        for payload in facts.values():
            for difference in payload.get("differences", []):
                identifier = difference.get("id")
                if identifier in records:
                    apply_reviewed_catalog_difference(records[identifier], difference, records,
                                                      verified, inclusive_tiers)
                    field, value = difference.get("field", ""), difference.get("page")
                    if field.startswith("price.") and catalog_fact_number(value) is not None:
                        destination = field.partition(".")[2]
                        catalog_assert_declared_rates_reached_card(
                            identifier, {destination: value}, records[identifier].get("price"), field)
                    elif (field in ("input", "cached_input", "batch_input", "batch_output") or
                          (field == "output" and difference.get("ours") ==
                           (records[identifier].get("price") or {}).get("out"))) and \
                            catalog_fact_number(value) is not None:
                        destination = FACT_PRICE_KEYS[field]
                        catalog_assert_declared_rates_reached_card(
                            identifier, {destination: value}, records[identifier].get("price"), field)
                    elif field == "long_context" and isinstance(value, dict):
                        long_actual = ((records[identifier].get("price") or {}).get("long_prompt") or {}).get("rates")
                        catalog_assert_declared_rates_reached_card(
                            identifier, catalog_fact_declared_rate_fields(value), long_actual, field)
                    elif field == "price" and isinstance(value, dict):
                        published = (value.get("peak") or value.get("international") or
                                     value.get("international_through_256k") or value)
                        if isinstance(published, dict):
                            catalog_assert_declared_rates_reached_card(
                                identifier, catalog_reviewed_price_dict_rates(published),
                                records[identifier].get("price"), "price")
                        tier_key = next((key for key in value if re.search(r"above_\d+k", key)), None)
                        if tier_key and isinstance(value[tier_key], dict):
                            long_actual = (((records[identifier].get("price") or {})
                                            .get("long_prompt") or {}).get("rates"))
                            catalog_assert_declared_rates_reached_card(
                                identifier, catalog_reviewed_price_dict_rates(value[tier_key]),
                                long_actual, tier_key)
        for identifier in additions:
            record = records[identifier]
            capabilities = record.get("capabilities", {})
            target = capabilities.get("vendor_successor_id")
            shutdown = capabilities.get("shutdown_date")
            if target in records and shutdown and shutdown <= verified:
                record["successor"] = {
                    "id": target, "decided": verified,
                    "basis": capabilities["vendor_status_source"],
                }
        for statement in sourced_aliases:
            record = records[statement["id"]]
            for alias in statement["aliases"]:
                if alias not in record["aliases"]:
                    record["aliases"].append(alias)
                    aliases.append(alias)
            record.setdefault("capabilities", {}).pop("aliases_exempt_reason", None)
        for identifier, target in served_successors.items():
            if identifier not in records or target not in records:
                raise ValueError(f"served successor lacks a catalog record: {identifier}, {target}")
            source = next((difference["url"] for payload in facts.values()
                           for difference in payload.get("differences", [])
                           if difference.get("id") == identifier and difference.get("field") == "status"), None)
            if source is None:
                raise ValueError(f"served successor lacks a vendor status source: {identifier}")
            records[identifier].setdefault("capabilities", {})["served_successor_id"] = target
            records[identifier]["successor"] = {"id": target, "decided": verified, "basis": source}
        return document

    destination = model_catalog.author_catalog_records(
        mutate, reason="Import official vendor catalog facts", layer="seed",
        not_offered_rate_classes=not_offered)
    return destination, additions, updates, aliases


def run_catalog_official_facts_import():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--facts", required=True)
    parser.add_argument("--verified", required=True)
    parser.add_argument("--exclude", action="append", default=[])
    parser.add_argument("--drop", action="append", default=[])
    parser.add_argument("--inclusive-tier", action="append", default=[])
    parser.add_argument("--served-successor", action="append", default=[], metavar="OLD=NEW")
    parser.add_argument("--supplement")
    args = parser.parse_args()
    served_successors = dict(item.split("=", 1) for item in args.served_successor)
    destination, additions, updates, aliases = load_catalog_official_facts(
        args.facts, args.verified, set(args.exclude), set(args.inclusive_tier),
        served_successors, args.supplement, args.drop)
    print(json.dumps({"destination": destination, "added": additions,
                      "updated": updates, "aliases": aliases}, indent=2))


if __name__ == "__main__":
    run_catalog_official_facts_import()
