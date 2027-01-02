
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-catalog-store-equivalence-")
#!/usr/bin/env python3
import os
import re
import sys
import tempfile

REPOSITORY_ROOT_TEXT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-catalog-equivalence-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(REPOSITORY_ROOT_TEXT, "src"))

import spendguard
spendguard.require()

import importlib.util
import importlib
import json
import pathlib

import spendguard.store.reference_data as _reference_data_package

_WORKTREE_REFERENCE_DATA = os.path.join(
    REPOSITORY_ROOT_TEXT, "src", "spendguard", "store", "reference_data")
if _WORKTREE_REFERENCE_DATA not in _reference_data_package.__path__:
    _reference_data_package.__path__.insert(0, _WORKTREE_REFERENCE_DATA)
importlib.invalidate_caches()
model_catalog = importlib.import_module("spendguard.store.reference_data.model_catalog")

REPOSITORY_ROOT = pathlib.Path(__file__).resolve().parents[1]
REFERENCE_DATA_DIRECTORY = REPOSITORY_ROOT / "src" / "spendguard" / "store" / "reference_data"
CATALOG_JSON_PATH = REFERENCE_DATA_DIRECTORY / "model_catalog.json"
CATALOG_SEED_PATH = REFERENCE_DATA_DIRECTORY / "catalog_seed.sql"
CATALOG_BUILDER_PATH = REPOSITORY_ROOT / "scripts" / "catalog" / "build_catalog_db.py"
PRICE_CORRUPTION_DELTA = 1


def _load_catalog_builder():
    specification = importlib.util.spec_from_file_location("equivalence_catalog_builder", CATALOG_BUILDER_PATH)
    if specification is None or specification.loader is None:
        raise RuntimeError(f"cannot load catalog builder from {CATALOG_BUILDER_PATH}")
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module.build_catalog_database


def _baseline_price_table(records):
    """Return (price_table, omitted_ids). A record with no current `in_` rate is omitted from the price table
    (matching as_price_table), but the omission is NOT silent here: the ids dropped are returned so the caller can
    prove every one of them is a legitimately-unpriced model (declares price_error / billing_exempt_reason /
    retired_alias_of), never a model that vanished without a trace."""
    result = {}
    omitted_ids = []
    for record_id, record in records.items():
        price = model_catalog.price_for_date_from_record(record) or {}
        if price.get("in_") is None or record.get("retired_alias_of"):
            omitted_ids.append(record_id)
            continue
        row = {key: price[key] for key in (
            "in_", "out", "cached_in", "cache_write", "cache_write_duration",
            "cache_write_1h", "cache_write_12h", "batch_in", "batch_out",
            "batch_cached_in", "batch_cache_write", "batch_cache_write_1h",
            "batch_cache_write_12h", "batch_state", "long_prompt", "not_offered_rate_classes",
        ) if key in price and price[key] is not None}
        implicit_writes = (record.get("capabilities") or {}).get("implicit_cache_writes")
        if isinstance(implicit_writes, dict):
            row["cache_write_behavior"] = "implicit" if implicit_writes["value"] else "explicit"
        if price.get("source"):
            row["_source"] = price["source"]
        result.setdefault(record.get("provider") or "?", {})[record.get("metered_id") or record_id] = row
    return result, omitted_ids


def _assert_equivalent(records, expected_price_table, expected_unit_prices):
    actual = model_catalog.all_records()
    assert actual, "catalog equivalence must never pass on an empty catalog"
    assert set(actual) == set(records)
    for record_id in sorted(records):
        assert actual[record_id] == records[record_id], record_id
        ceiling = (records[record_id].get("output_ceiling") or {}).get("value")
        expected_ceiling = int(ceiling) if ceiling else None
        assert model_catalog.published_ceiling(record_id) == expected_ceiling, record_id
    assert model_catalog.as_price_table() == expected_price_table
    assert model_catalog.unit_price_table() == expected_unit_prices


def _seed_without_one_model(seed_text):
    """Remove one model AND its FK child rows (model_aliases, lane_spellings, …) — an ON DELETE CASCADE enacted
    in text. Parsing only (the id is the first quoted VALUES field of a fixed INSERT shape), never a decision.
    Dropping only the parent INSERT would orphan its child rows and raise a FOREIGN KEY error at build time,
    which masks the id-set assertion this mutation proof exists to make — and makes the proof depend on which
    model the generator happens to emit first (a childless one passed, a model-with-aliases did not)."""
    _first_value = re.compile(r"VALUES\s*\('((?:[^']|'')*)'")
    lines = seed_text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("INSERT INTO models "):
            match = _first_value.search(line)
            if not match:
                raise AssertionError("model INSERT has no parseable id")
            removed_id = match.group(1)
            kept = []
            for other in (*lines[:index], *lines[index + 1:]):
                child = _first_value.search(other)
                if (other.startswith("INSERT INTO ") and not other.startswith("INSERT INTO models ")
                        and child and child.group(1) == removed_id):
                    continue  # orphaned child of the removed model — cascade it out
                kept.append(other)
            return "\n".join((*kept, ""))
    raise AssertionError("generated seed has no model INSERT to remove")


def _seed_with_corrupt_price(seed_text, records):
    target_id, target = next((item for item in sorted(records.items()) if item[1].get("price")))
    original_price = target["price"]
    corrupt_price = dict(original_price)
    corrupt_price["in_"] += PRICE_CORRUPTION_DELTA
    original_json = json.dumps(original_price, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    corrupt_json = json.dumps(corrupt_price, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    target_marker = "'" + target_id.replace("'", "''") + "'"
    lines = seed_text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("INSERT INTO models ") and target_marker in line and original_json in line:
            lines[index] = line.replace(original_json, corrupt_json, 1)
            return "\n".join((*lines, ""))
    raise AssertionError(f"generated seed has no priced INSERT for {target_id}")


def main():
    baseline_document = model_catalog.catalog_seed_document()
    baseline_records = baseline_document["models"]
    expected_price_table, omitted_from_price_table = _baseline_price_table(baseline_records)
    # Completeness proof: a model may leave the price table ONLY by declaring why it is unpriced. Any omission with
    # no price_error / billing_exempt_reason / retired_alias_of would be a silent drop — fail RED instead.
    for omitted_id in omitted_from_price_table:
        omitted_record = baseline_records[omitted_id]
        assert (omitted_record.get("price_error") or omitted_record.get("billing_exempt_reason")
                or omitted_record.get("retired_alias_of")
                or (omitted_record.get("availability") or {}).get("answer_only")), (
            f"{omitted_id} is omitted from the price table but declares no price_error, billing_exempt_reason, "
            f"or retired_alias_of — a silent drop")
    expected_unit_prices = baseline_document.get("unit_prices") or {}
    seed_text = CATALOG_SEED_PATH.read_text(encoding="utf-8")
    build_catalog_database = _load_catalog_builder()

    with tempfile.TemporaryDirectory() as temporary_directory:
        temporary_root = pathlib.Path(temporary_directory)
        model_catalog.set_catalog_home_provider(lambda: temporary_root)
        seed_under_test = temporary_root / model_catalog._CATALOG_SEED_FILENAME
        seed_under_test.write_text(seed_text, encoding="utf-8")
        workspace_token = model_catalog._CATALOG_WORKSPACE.set(str(temporary_root))
        original_database_path = model_catalog._CATALOG_DATABASE_PATH
        try:
            _assert_catalog_mutations_detected(temporary_root, seed_under_test, seed_text, build_catalog_database,
                                               baseline_records, expected_price_table, expected_unit_prices)
        finally:
            model_catalog._CATALOG_DATABASE_PATH = original_database_path
            model_catalog._CATALOG_WORKSPACE.reset(workspace_token)
            model_catalog._clear_catalog_generation_caches()

    print(f"PASS catalog equivalence ids={len(baseline_records)} mutation_missing=RED mutation_price=RED restored=GREEN")
    return 0


def _assert_catalog_mutations_detected(temporary_root, seed_under_test, seed_text, build_catalog_database,
                                       baseline_records, expected_price_table, expected_unit_prices):
    """Pair each compiled mutation with its own seed, as the runtime now requires."""

    good_database = temporary_root / "catalog.sqlite"
    build_catalog_database(seed_under_test, good_database)
    model_catalog._CATALOG_DATABASE_PATH = str(good_database)
    _assert_equivalent(baseline_records, expected_price_table, expected_unit_prices)

    # Mutation proof A: dropping one model INSERT must make the whole-catalog id-set assertion go RED.
    seed_under_test.write_text(_seed_without_one_model(seed_text), encoding="utf-8")
    missing_database = temporary_root / "missing_model.sqlite"
    build_catalog_database(seed_under_test, missing_database)
    model_catalog._CATALOG_DATABASE_PATH = str(missing_database)
    try:
        _assert_equivalent(baseline_records, expected_price_table, expected_unit_prices)
    except AssertionError:
        pass
    else:
        raise AssertionError("mutation proof failed: deleted model INSERT stayed GREEN")

    # Mutation proof B: corrupting one authored input price must make field/price equality go RED.
    seed_under_test.write_text(_seed_with_corrupt_price(seed_text, baseline_records), encoding="utf-8")
    corrupt_database = temporary_root / "corrupt_price.sqlite"
    build_catalog_database(seed_under_test, corrupt_database)
    model_catalog._CATALOG_DATABASE_PATH = str(corrupt_database)
    try:
        _assert_equivalent(baseline_records, expected_price_table, expected_unit_prices)
    except AssertionError:
        pass
    else:
        raise AssertionError("mutation proof failed: corrupted price stayed GREEN")

    seed_under_test.write_text(seed_text, encoding="utf-8")
    model_catalog._CATALOG_DATABASE_PATH = str(good_database)
    _assert_equivalent(baseline_records, expected_price_table, expected_unit_prices)


if __name__ == "__main__":
    raise SystemExit(main())
