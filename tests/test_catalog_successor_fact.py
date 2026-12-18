#!/usr/bin/env python3
"""Successor facts are preserved and reference a current same-provider record."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-catalog-successor-fact-')
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard import config, saas
from spendguard.manage.admission import model_preflight
from spendguard.store.reference_data import model_catalog
from spendguard.store.reference_data.catalog_seed_rendering import render_catalog_seed

SCHEMA = Path(model_catalog.__file__).with_name("catalog_schema.sql")
FACT = {"id": "current", "decided": "2026-12-11", "basis": "reviewed source"}


def test_catalog_successor_round_trip():
    records = {"old": {"id": "old", "provider": "vendor", "successor": FACT},
               "current": {"id": "current", "provider": "vendor"}}
    assert model_catalog.CATALOG_DEFAULT_FACT_OWNERS["successor"] == "seed"
    seed = render_catalog_seed({"models": records}, SCHEMA.read_text(),
                               provenance_authored="authored", provenance_sourced="sourced")
    connection = sqlite3.connect(":memory:")
    connection.executescript(seed)
    try:
        assert model_catalog._catalog_document_from_sqlite_bytes(connection.serialize())["models"] == records
    finally:
        connection.close()
    assert not model_catalog.validate_catalog(records)


def test_catalog_successor_integrity():
    old = {"id": "old", "provider": "vendor", "successor": FACT}
    target = {"id": "current", "provider": "vendor"}
    cases = [
        {"old": {**old, "retired_alias_of": "current"}, "current": target},
        {"old": old},
        {"old": old, "current": {**target, "provider": "other"}},
        {"old": {**old, "successor": {**FACT, "id": "old"}}},
        {"old": old, "current": {**target, "successor": {**FACT, "id": "old"}}},
        {"old": {**old, "successor": {**FACT, "basis": ""}}, "current": target},
        {"old": {**old, "successor": {**FACT, "decided": "not-a-date"}}, "current": target},
        {"old": {**old, "successor": None}, "current": target},
    ]
    for records in cases:
        assert model_catalog.validate_catalog(records), records


def test_seed_successor_survives_old_and_conflicting_overlays():
    seed = {"models": {"old": {"id": "old", "provider": "vendor", "successor": FACT}}}
    for overlay in ({"id": "old", "provider": "vendor"},
                    {"id": "old", "provider": "vendor", "successor": {**FACT, "id": "other"}}):
        payload = json.dumps({"models": {"old": overlay}}).encode()
        assert model_catalog._merged_records(json.dumps(seed).encode(), payload, payload)["old"]["successor"] == FACT
    seed_without_fact = {"models": {"old": {"id": "old", "provider": "vendor"}}}
    assert "successor" not in model_catalog._merged_records(json.dumps(seed_without_fact).encode(), payload, payload)["old"]


def test_seed_successor_survives_old_overlay_and_both_sync_writers():
    old = {"id": "old", "provider": "vendor"}
    seed = {"models": {"old": {**old, "successor": FACT},
                       "current": {"id": "current", "provider": "vendor"}}}
    conflicting = {**old, "successor": {**FACT, "id": "other"}}
    with TemporaryDirectory(prefix=__name__) as directory, patch.object(config, "HOME", Path(directory)), \
         model_catalog.catalog_source_override(seed):
        Path(model_catalog.catalog_authoring_path()).write_text(json.dumps({"models": {"old": old}}))
        assert model_catalog.model_record("old")["successor"] == FACT
        with patch.object(model_preflight._execution_accessors, "resolve_metered_fallback_id", return_value=("old", None)), \
             patch.object(model_preflight._execution_accessors, "resolve_served_check", return_value="stale"), \
             patch.object(model_preflight.pricing, "realtime_cost", return_value=0):
            rows = model_preflight.preflight_models(["vendor:old"], correct=False)
            assert FACT["id"] in model_preflight.format_preflight(rows)
        with patch.object(saas, "_request", return_value={"models": {"old": conflicting}}):
            saas.sync_catalog_overlay()
        assert model_catalog.model_record("old")["successor"] == FACT
        models = json.loads(json.dumps(seed["models"]))
        model_catalog.merge_upstream_catalog_updates(models, {"old": conflicting}, FACT["decided"], "litellm")
        assert models["old"]["successor"] == FACT


def test_seed_dispatch_id_survives_overlays_and_sync():
    seed = {"models": {"old": {"id": "old", "provider": "vendor",
                               "capabilities": {"dispatch_id": "historical", "vision": False}}}}
    for capabilities in ({"vision": True}, {"dispatch_id": "wrong", "vision": True}):
        overlay = {"models": {"old": {"id": "old", "provider": "vendor", "capabilities": capabilities}}}
        payload = json.dumps(overlay).encode()
        record = model_catalog._merged_records(json.dumps(seed).encode(), payload, payload)["old"]
        assert record["capabilities"] == {"dispatch_id": "historical", "vision": True}
    for upstream in ("server", "litellm"):
        models = json.loads(json.dumps(seed["models"]))
        model_catalog.merge_upstream_catalog_updates(models, overlay["models"], FACT["decided"], upstream)
        assert models["old"]["capabilities"]["dispatch_id"] == "historical"
    seed["models"]["old"]["capabilities"].pop("dispatch_id")
    assert "dispatch_id" not in model_catalog._merged_records(json.dumps(seed).encode(), payload, payload)["old"]["capabilities"]


if __name__ == "__main__":
    test_catalog_successor_round_trip()
    test_catalog_successor_integrity()
    test_seed_successor_survives_old_and_conflicting_overlays()
    test_seed_successor_survives_old_overlay_and_both_sync_writers()
    test_seed_dispatch_id_survives_overlays_and_sync()
    print("catalog successor facts: PASS")
