#!/usr/bin/env python3
"""Apply reviewed vendor Batch facts through the catalog authoring gateway."""

import argparse
import json
from decimal import Decimal
from pathlib import Path

from spendguard.store.reference_data import model_catalog
from spendguard.store.reference_data.catalog_seed_rendering import (
    BATCH_STATE_NOT_OFFERED, BATCH_STATE_NOT_STATED, BATCH_STATE_PUBLISHED,
)


def apply_batch_state_review(review_path, report_path=None):
    review = json.loads(Path(review_path).read_text(encoding="utf-8"))
    records = model_catalog.catalog_seed_document()["models"]
    expected = {identifier for identifier, record in records.items()
                if (model_catalog.price_for_date_from_record(record) or {}).get("in_") is not None}
    decisions = {}
    for identifier in expected:
        record = records[identifier]
        card = model_catalog.price_for_date_from_record(record)
        provider = record["provider"]
        source = review["vendor_pages"][provider]
        fact = {"source": source, "verified": review["checked_date"]}
        published = review["published_rates"].get(identifier)
        if published is not None:
            fact["state"] = BATCH_STATE_PUBLISHED
            if "input_fraction" in published:
                fact["batch_in"] = float(Decimal(str(card["in_"])) * Decimal(str(published["input_fraction"])))
                fact["batch_out"] = float(Decimal(str(card["out"])) * Decimal(str(published["input_fraction"])))
            else:
                fact.update(published)
        elif (identifier in review["withdraw_existing_batch"]
              or identifier in review["explicit_not_offered"]
              or provider in review["exhaustive_batch_model_lists"]
              and identifier not in review["exhaustive_batch_model_lists"][provider]):
            fact["state"] = (BATCH_STATE_NOT_STATED if identifier in review["withdraw_existing_batch"]
                             else BATCH_STATE_NOT_OFFERED)
        elif all(card.get(field) is not None for field in model_catalog.CATALOG_BATCH_RATE_FIELDS):
            fact["state"] = BATCH_STATE_PUBLISHED
        else:
            fact["state"] = BATCH_STATE_NOT_STATED
        decisions[identifier] = fact
    unknown = (set(review["published_rates"]) | set(review["withdraw_existing_batch"])
               | set(review["explicit_not_offered"])) - expected
    if unknown:
        raise ValueError(f"review names unpriced or unknown models: {sorted(unknown)}")

    def apply_review_to_seed(document, snapshot):
        for identifier, fact in decisions.items():
            record = document["models"][identifier]
            provider = record["provider"]
            cards = [record.get("price"), *(record.get("price_intervals") or [])]
            for card in cards:
                if not isinstance(card, dict) or card.get("in_") is None:
                    continue
                state = fact["state"]
                if state == BATCH_STATE_PUBLISHED:
                    for field in model_catalog.CATALOG_BATCH_RATE_FIELDS:
                        if field in fact:
                            card[field] = fact[field]
                    if any(card.get(field) is None for field in model_catalog.CATALOG_BATCH_RATE_FIELDS):
                        state = BATCH_STATE_NOT_STATED
                    if "batch_cached_in" in fact:
                        card["batch_cached_in"] = fact["batch_cached_in"]
                    elif (state == BATCH_STATE_PUBLISHED and card.get("cached_in") is not None
                          and provider in review["batch_cached_fraction_by_vendor"]):
                        fraction = Decimal(str(review["batch_cached_fraction_by_vendor"][provider]))
                        card["batch_cached_in"] = float(Decimal(str(card["cached_in"])) * fraction)
                if state != BATCH_STATE_PUBLISHED:
                    for field in (*model_catalog.CATALOG_BATCH_RATE_FIELDS, "batch_cached_in",
                                  "batch_cache_write", "batch_cache_write_1h", "batch_cache_write_12h"):
                        card.pop(field, None)
                unavailable = set(card.get("not_offered_rate_classes") or ())
                unavailable.difference_update(model_catalog.CATALOG_BATCH_RATE_FIELDS)
                if unavailable:
                    card["not_offered_rate_classes"] = sorted(unavailable)
                else:
                    card.pop("not_offered_rate_classes", None)
                card["batch_state"] = {"state": state, "source": fact["source"],
                                       "verified": fact["verified"]}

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
