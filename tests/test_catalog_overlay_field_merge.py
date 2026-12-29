"""Catalog overlays retain known facts and apply newer sourced facts."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-overlay-fields-")

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard import config
from spendguard.generate.execution import resolve_safe_input_chars
from spendguard.store.reference_data import model_catalog


def test_overlay_unknown_fields_keep_shipped_facts():
    floor = model_catalog.all_records()
    identifier = "kimi-k3"
    shipped = floor[identifier]
    assert shipped["context_window"]["value"] == 1_048_576
    safe_limits = {name: resolve_safe_input_chars(name, reply_tokens=0, prompt_tokens=0)
                   for name in (identifier, f"moonshot:{identifier}")}
    old = next(record for record in floor.values() if record.get("successor"))
    overlay = {identifier: {"id": identifier, "context_window": None, "price": None},
               old["id"]: {"id": old["id"]}}
    with TemporaryDirectory(prefix=__name__) as directory, patch.object(config, "HOME", Path(directory)):
        Path(model_catalog.catalog_authoring_path()).write_text(json.dumps({"models": overlay}))
        for name in (identifier, f"moonshot:{identifier}"):
            assert model_catalog.context_window(name) == shipped["context_window"]["value"]
            assert resolve_safe_input_chars(name, reply_tokens=0, prompt_tokens=0) == safe_limits[name]
        assert model_catalog.model_record(identifier)["price"] == shipped["price"]
        assert model_catalog.model_record(old["id"])["successor"] == old["successor"]


def test_overlay_sourced_freshness_and_unsourced_precedence():
    name = "fixture-model"
    floor = {"models": {name: {"id": name, "context_window": {"value": 100, "source": "vendor", "verified": "2026-01-01"}}}}
    def merged(fact):
        overlay = {"models": {name: {"id": name, "context_window": fact}}}
        return model_catalog._merged_records(json.dumps(floor).encode(), json.dumps(overlay).encode(), None)[name]
    assert merged({"value": 200, "source": "vendor", "verified": "2026-02-01"})["context_window"]["value"] == 200
    assert merged({"value": 300})["context_window"]["value"] == 100
    assert merged({"value": 50, "source": "vendor", "verified": "2025-01-01"})["context_window"]["value"] == 100


def test_null_price_keeps_shipped_price():
    name = "fixture-priced-model"
    price = {"in_": 1, "out": 2, "source": "vendor", "verified": "2026-01-01"}
    floor = {"models": {name: {"id": name, "price": price}}}
    overlay = {"models": {name: {"id": name, "price": None}}}
    merged = model_catalog._merged_records(json.dumps(floor).encode(), json.dumps(overlay).encode(), None)
    assert merged[name]["price"] == price


def test_partial_sourced_facts_keep_known_nested_fields():
    old_window = {"value": 100, "source": "vendor", "verified": "2026-01-01"}
    new_unknown = {"value": None, "source": "vendor", "verified": "2026-02-01"}
    assert model_catalog._merge_catalog_overlay_fact(old_window, new_unknown) == old_window
    assert model_catalog._merge_catalog_overlay_fact(old_window, {"source": "vendor"}) == old_window
    old_price = {"in_": 1, "out": 2, "source": "vendor", "verified": "2026-01-01"}
    new_price = {"in_": 3, "out": None, "source": "vendor", "verified": "2026-02-01"}
    merged_price = model_catalog._merge_catalog_overlay_fact(old_price, new_price)
    assert merged_price["in_"] == 3
    assert merged_price["out"] == 2


def test_local_opus_record_inherits_packaged_structured_output_facts():
    identifier = "claude-opus-5-6"
    local = {"models": {identifier: {"id": identifier, "provider": "anthropic",
                                     "price": {"in_": 4, "out": 20, "source": "vendor",
                                               "verified": "2026-12-28"}}}}
    with TemporaryDirectory(prefix=__name__) as directory, patch.object(config, "HOME", Path(directory)):
        Path(model_catalog.catalog_authoring_path()).write_text(json.dumps(local))
        record = model_catalog.model_record(identifier)
        assert record["context_window"]["value"] == 1_000_000
        assert model_catalog.anthropic_forced_tool_choice_fact(identifier) is False
        assert record["price"]["cache_write_1h"] == 8


if __name__ == "__main__":
    test_overlay_unknown_fields_keep_shipped_facts()
    test_overlay_sourced_freshness_and_unsourced_precedence()
    test_null_price_keeps_shipped_price()
    test_partial_sourced_facts_keep_known_nested_fields()
    test_local_opus_record_inherits_packaged_structured_output_facts()
    print("catalog overlay field merge: PASS")
