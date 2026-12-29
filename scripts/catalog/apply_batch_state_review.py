#!/usr/bin/env python3
"""Apply reviewed vendor Batch facts through the catalog authoring gateway."""

import argparse
import json
from decimal import Decimal
from pathlib import Path

from spendguard.store.reference_data import model_catalog
from spendguard.store.reference_data.catalog_seed_rendering import (
    BATCH_ALL_RATE_FIELDS, BATCH_BASE_FIELDS, BATCH_STATE_NOT_OFFERED,
    BATCH_STATE_NOT_STATED, BATCH_STATE_PUBLISHED,
)

MODEL_PAGE_BATCH_SUPPORTED = "supported"


def reviewed_batch_rate_bases(card, provider, identifier, review):
    """Resolve printed cells first, then only explicitly applicable discounts."""
    printed = review["printed_rates"].get(identifier, {})
    additions = set(review["added_discount_fields"].get(identifier, ()))
    if identifier in review.get("supported_model_pages", {}):
        support = review.get("model_page_batch_support", {}).get(identifier)
        if support != MODEL_PAGE_BATCH_SUPPORTED:
            return {}, {}
    discount = review["discounts"].get(provider)
    if additions and discount is None:
        raise ValueError(f"{identifier}: added Batch fields lack a stated discount")
    rates = {}
    bases = {}
    for field in BATCH_ALL_RATE_FIELDS:
        base = BATCH_BASE_FIELDS[field]
        cell = printed.get(field)
        if cell is not None:
            rates[field] = float(Decimal(cell.removeprefix("$").replace(",", "")))
            bases[field] = {"kind": "printed", "cell": cell}
        elif (provider not in review["printed_only_vendors"] or field in additions) and field not in review["absent_rate_fields"].get(identifier, ()):
            previous = card.get(field)
            if discount is not None and (previous is not None or field in additions):
                amount = Decimal(str(card[base])) * Decimal(str(discount["multiplier"]))
                if previous is not None and field not in additions and Decimal(str(previous)) != amount:
                    raise ValueError(f"{identifier}: {field} disagrees with stated discount")
                rates[field] = float(amount)
                bases[field] = {"kind": "stated_discount", "sentence": discount["sentence"],
                                "multiplier": discount["multiplier"], "base": base,
                                "source": discount.get("source", review["vendor_pages"][provider]),
                                "verified": review["checked_date"]}
    return rates, bases


def apply_batch_state_review(review_path, report_path=None):
    review = json.loads(Path(review_path).read_text(encoding="utf-8"))
    records = model_catalog.catalog_seed_document()["models"]
    expected = {identifier for identifier, record in records.items()
                if (model_catalog.price_for_date_from_record(record) or {}).get("in_") is not None}
    named = (set(review["printed_rates"]) | set(review["added_discount_fields"])
             | set(review["withdraw_existing_batch"]) | set(review["explicit_not_offered"]))
    if named - expected:
        raise ValueError(f"review names unpriced or unknown models: {sorted(named - expected)}")

    def apply_review_to_seed(document, snapshot):
        for identifier in expected:
            record = document["models"][identifier]
            provider = record["provider"]
            cards = [record.get("price"), *(record.get("price_intervals") or [])]
            for card in cards:
                if not isinstance(card, dict) or card.get("in_") is None:
                    continue
                page_support = review.get("model_page_batch_support", {}).get(identifier)
                excluded = (page_support == BATCH_STATE_NOT_OFFERED
                            or identifier in review["withdraw_existing_batch"]
                            or identifier in review["explicit_not_offered"]
                            or provider in review["exhaustive_batch_model_lists"]
                            and identifier not in review["exhaustive_batch_model_lists"][provider])
                rates, bases = ({}, {}) if excluded else reviewed_batch_rate_bases(
                    card, provider, identifier, review)
                for field in BATCH_ALL_RATE_FIELDS:
                    card.pop(field, None)
                card.update(rates)
                state = (BATCH_STATE_NOT_STATED if identifier in review["withdraw_existing_batch"]
                         or identifier in review.get("supported_model_pages", {}) and page_support is None
                         else BATCH_STATE_NOT_OFFERED if excluded else
                         BATCH_STATE_PUBLISHED if rates else BATCH_STATE_NOT_STATED)
                unavailable = set(card.get("not_offered_rate_classes") or ())
                unavailable.difference_update(BATCH_ALL_RATE_FIELDS)
                if unavailable:
                    card["not_offered_rate_classes"] = sorted(unavailable)
                else:
                    card.pop("not_offered_rate_classes", None)
                card["batch_state"] = {"state": state, "source": (
                    discount.get("source", review["vendor_pages"][provider])
                    if (discount := review["discounts"].get(provider)) and bases
                    and any(basis["kind"] == "stated_discount" for basis in bases.values())
                    else review["vendor_pages"][provider]),
                                       "verified": review["checked_date"], "rates": bases}
                support_source = review.get("supported_model_pages", {}).get(identifier)
                if support_source is not None:
                    card["batch_state"]["support_source"] = support_source
                    card["batch_state"]["source"] = support_source
                long = (card.get("long_prompt") or {}).get("rates")
                if long is not None:
                    long_review = {**review, "printed_rates": review["printed_long_rates"],
                                   "added_discount_fields": {}}
                    long_rates, long_bases = reviewed_batch_rate_bases(
                        long, provider, identifier, long_review)
                    for field in BATCH_ALL_RATE_FIELDS:
                        long.pop(field, None)
                    long.update(long_rates)
                    card["batch_state"]["long_rates"] = long_bases

    model_catalog.author_catalog_records(apply_review_to_seed, reason=review["reason"], layer="seed")
    if report_path is not None:
        rows = ["# Packaged model Batch state review", "", "| Vendor | Model | State | Source |",
                "| --- | --- | --- | --- |"]
        for identifier, record in sorted(model_catalog.catalog_seed_document()["models"].items()):
            card = model_catalog.price_for_date_from_record(record)
            if not card or card.get("in_") is None or card.get("out") is None:
                continue
            state = card["batch_state"]
            rows.append(f"| {record['provider']} | `{identifier}` | {state['state']} | "
                        f"[{state['verified']}]({state['source']}) |")
        Path(report_path).write_text("\n".join(rows) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("review", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    apply_batch_state_review(args.review, args.report)


if __name__ == "__main__":
    main()
