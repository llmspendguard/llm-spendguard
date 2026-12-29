"""Packaged and locally authored price cards declare one sourced Batch state."""

import copy
import datetime
from pathlib import Path
import tempfile
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home, run_pytest_style

align_test_startup_home(prefix=__name__)

from spendguard.store.configuration import config  # noqa: E402
from spendguard.store.reference_data import catalog_price_authoring, model_catalog  # noqa: E402
from spendguard.store.reference_data.catalog_seed_rendering import render_catalog_seed  # noqa: E402
from spendguard.interface import mcp_server  # noqa: E402


BATCH_CONTRACT_FLOOR_MODEL = "claude-opus-5-6"
BATCH_CONTRACT_HALF_FILLED_MODEL = "claude-opus-4-1"
BATCH_CONTRACT_SOURCE = "owner supplied price evidence"
BATCH_CONTRACT_DATE = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
BATCH_CONTRACT_STATES = frozenset(("published", "not_offered", "not_stated"))
BATCH_CONTRACT_RATE_FIELDS = ("batch_in", "batch_out")
BATCH_CONTRACT_NEW_MODEL = "owner-batch-state-example"
BATCH_CONTRACT_PROVIDER = "owner"
BATCH_CONTRACT_INPUT_RATE = 1
BATCH_CONTRACT_OUTPUT_RATE = 2
BATCH_CONTRACT_WORKSPACE = "workspace"
BATCH_CONTRACT_TEMP_PREFIX = "catalog-batch-state-"
BATCH_CONTRACT_AUTHORED_PROVENANCE = "author"
BATCH_CONTRACT_SOURCED_PROVENANCE = "source"


def test_every_packaged_priced_model_declares_sourced_batch_state():
    records = model_catalog.catalog_seed_document()["models"]
    missing = []
    for name, record in records.items():
        cards = [record.get("price"), *(record.get("price_intervals") or [])]
        for card in cards:
            if not card or card.get("in_") is None or card.get("out") is None:
                continue
            state = card.get("batch_state") or {}
            rate_presence = [card.get(field) is not None for field in BATCH_CONTRACT_RATE_FIELDS]
            rates_present = all(rate_presence)
            try:
                checked = datetime.date.fromisoformat(state.get("verified", ""))
            except (TypeError, ValueError):
                checked = None
            valid = (state.get("state") in BATCH_CONTRACT_STATES
                     and isinstance(state.get("source"), str) and state["source"].startswith("https://")
                     and checked is not None and checked <= datetime.datetime.now(datetime.timezone.utc).date()
                     and len(set(rate_presence)) == 1
                     and (state["state"] == "published") == rates_present)
            if not valid:
                missing.append(name)
    assert not missing, f"priced cards without a sourced, consistent Batch state: {missing}"


def test_half_filled_packaged_card_fails_by_model_name():
    record = copy.deepcopy(model_catalog.catalog_seed_document()["models"][BATCH_CONTRACT_HALF_FILLED_MODEL])
    card = record["price"]
    assert all(card.get(field) is not None for field in BATCH_CONTRACT_RATE_FIELDS)
    card.pop("batch_out")
    problems = model_catalog.validate_catalog({BATCH_CONTRACT_HALF_FILLED_MODEL: record})
    assert any(BATCH_CONTRACT_HALF_FILLED_MODEL in problem and "Batch" in problem for problem in problems), problems


def test_local_base_only_card_retains_packaged_batch_rates():
    floor = model_catalog.catalog_seed_document()["models"][BATCH_CONTRACT_FLOOR_MODEL]
    floor_card = model_catalog.price_for_date_from_record(floor)
    with tempfile.TemporaryDirectory(prefix=BATCH_CONTRACT_TEMP_PREFIX) as temporary:
        root = Path(temporary)
        with patch.object(config, "HOME", root), model_catalog.catalog_authoring_workspace(root / BATCH_CONTRACT_WORKSPACE):
            _, authored = catalog_price_authoring.set_catalog_model_price(
                BATCH_CONTRACT_FLOOR_MODEL, input=floor_card["in_"], output=floor_card["out"],
                source=BATCH_CONTRACT_SOURCE, verified=BATCH_CONTRACT_DATE)
            result = model_catalog.model_price(BATCH_CONTRACT_FLOOR_MODEL)
            for field in BATCH_CONTRACT_RATE_FIELDS:
                assert result[field] == floor_card[field], (field, result)
            assert result["batch_state"]["state"] == "published", result
            assert authored["batch_state"]["state"] == "published", authored


def test_seed_renderer_refuses_new_priced_card_without_batch_state():
    record = {"id": BATCH_CONTRACT_NEW_MODEL, "provider": BATCH_CONTRACT_PROVIDER, "price": {
        "in_": BATCH_CONTRACT_INPUT_RATE, "out": BATCH_CONTRACT_OUTPUT_RATE,
        "source": BATCH_CONTRACT_SOURCE, "verified": BATCH_CONTRACT_DATE}}
    try:
        render_catalog_seed({"models": {record["id"]: record}}, "",
                            provenance_authored=BATCH_CONTRACT_AUTHORED_PROVENANCE,
                            provenance_sourced=BATCH_CONTRACT_SOURCED_PROVENANCE)
    except ValueError as error:
        assert record["id"] in str(error) and "Batch" in str(error), error
    else:
        raise AssertionError("seed renderer accepted a priced card without Batch state")


def test_hand_added_card_reports_not_stated_on_models_view():
    with tempfile.TemporaryDirectory(prefix=BATCH_CONTRACT_TEMP_PREFIX) as temporary:
        root = Path(temporary)
        with patch.object(config, "HOME", root), model_catalog.catalog_authoring_workspace(root / BATCH_CONTRACT_WORKSPACE):
            _, authored = catalog_price_authoring.set_catalog_model_price(
                BATCH_CONTRACT_NEW_MODEL, input=BATCH_CONTRACT_INPUT_RATE,
                output=BATCH_CONTRACT_OUTPUT_RATE, provider=BATCH_CONTRACT_PROVIDER,
                source=BATCH_CONTRACT_SOURCE, verified=BATCH_CONTRACT_DATE)
            assert authored["batch_state"]["state"] == "not_stated", authored
            assert "not stated" in authored["batch_notice"], authored
            models = mcp_server.capability_models_operation({})["models"]
            matches = [row for row in models if row["model"] == BATCH_CONTRACT_NEW_MODEL]
            assert len(matches) == 1 and matches[0]["batch_state"]["state"] == "not_stated", matches


if __name__ == "__main__":
    raise SystemExit(run_pytest_style(globals()))
