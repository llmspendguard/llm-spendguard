#!/usr/bin/env python3
"""Successor facts are preserved and reference a current same-provider record."""
import sqlite3
from pathlib import Path

from spendguard.store.reference_data import model_catalog
from spendguard.store.reference_data.catalog_seed_rendering import render_catalog_seed

SCHEMA = Path(model_catalog.__file__).with_name("catalog_schema.sql")
FACT = {"id": "current", "decided": "2026-12-11", "basis": "reviewed source"}


def test_catalog_successor_round_trip():
    records = {"old": {"id": "old", "provider": "vendor", "successor": FACT},
               "current": {"id": "current", "provider": "vendor"}}
    assert model_catalog.CATALOG_DEFAULT_FACT_OWNERS["successor"] == "server"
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


if __name__ == "__main__":
    test_catalog_successor_round_trip()
    test_catalog_successor_integrity()
    print("catalog successor facts: PASS")
