"""Catalog mode facts determine model lists and release acceptance routes."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-catalog-kinds-")

import copy
import json
from pathlib import Path
import runpy
import tempfile
from unittest.mock import patch

from spendguard.generate.execution import adapters
from spendguard.generate.execution import submit
from spendguard.analyze.measurement import usage_bank
from spendguard.platform import distribution
from spendguard.store.reference_data import model_catalog


CATALOG_PATH = Path(__file__).resolve().parents[1] / "src/spendguard/store/reference_data/model_catalog.json"
SEED_GENERATOR_PATH = Path(__file__).resolve().parents[1] / "scripts/catalog/gen_catalog_seed.py"
SCHEMA_PATH = Path(__file__).resolve().parents[1] / "src/spendguard/store/reference_data/catalog_schema.sql"
EMBEDDING_PROVIDER = "voyage"
EMBEDDING_PROVIDER_KINDS = frozenset(("embedding", "rerank"))
ROBOTICS_PROVIDER = "gemini"
ROBOTICS_STANDARD_MODEL = "gemini-robotics-er-2-preview"
ROBOTICS_STREAMING_MODEL = "gemini-robotics-er-2-streaming-preview"
UNKNOWN_KIND = "unrecognized-catalog-kind"
CHAT_BATCH_ENDPOINT = "/v1/chat/completions"


def test_catalog_kind_facts_cover_vendor_models():
    records = model_catalog.all_records()
    voyage = {model: record for model, record in records.items() if record.get("provider") == EMBEDDING_PROVIDER}
    assert voyage
    assert {record["capabilities"]["mode"] for record in voyage.values()} == EMBEDDING_PROVIDER_KINDS
    assert {model for provider, model in model_catalog.embedding_models(EMBEDDING_PROVIDER)} == {
        record.get("metered_id") or model for model, record in voyage.items()
        if record["capabilities"]["mode"] == "embedding" and not model_catalog.catalog_model_stopped(record)
        and not (record.get("availability") or {}).get("answer_only")}
    assert records[ROBOTICS_STANDARD_MODEL]["capabilities"]["mode"] == "chat"
    assert records[ROBOTICS_STREAMING_MODEL]["capabilities"]["mode"] == "live"


def test_release_estimate_excludes_non_prompt_vendor():
    assert EMBEDDING_PROVIDER not in distribution.acceptance_route_names("metered_provider")
    rows = [row for row in distribution.acceptance_rows("before_publish")
            if row["route_kind"] == "metered_provider"]
    assert rows and all(row["route"] != EMBEDDING_PROVIDER for row in rows)
    promises = {promise.id: promise for promise in distribution.load_acceptance_promises()}
    estimate = distribution.estimate_release_acceptance(rows, promises)
    unknown_bounds = [row for row in estimate["rows"] if row["max_metered_usd"] is None]
    assert (estimate["max_metered_usd"] is None) == bool(unknown_bounds)
    assert all("unpriced" in row["note"] or "unavailable" in row["note"] for row in unknown_bounds), unknown_bounds
    assert not any(EMBEDDING_PROVIDER in row["id"] for row in estimate["rows"])


def test_seed_generator_names_unknown_kind():
    document = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    model_id = next(iter(document["models"]))
    document = {"models": {model_id: copy.deepcopy(document["models"][model_id])}}
    document["models"][model_id]["capabilities"]["mode"] = UNKNOWN_KIND
    problems = model_catalog.validate_catalog(models=document["models"])
    assert any(model_id in problem and UNKNOWN_KIND in problem for problem in problems)
    generator = runpy.run_path(str(SEED_GENERATOR_PATH))["generate_seed"]
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "catalog.json"
        output = Path(directory) / "seed.sql"
        source.write_text(json.dumps(document), encoding="utf-8")
        try:
            generator(source, SCHEMA_PATH, output)
        except ValueError as error:
            assert model_id in str(error) and UNKNOWN_KIND in str(error)
        else:
            raise AssertionError(f"unknown mode for {model_id} was accepted")


def test_chat_refuses_non_prompt_model_before_dispatch():
    records = model_catalog.all_records()
    for kind in EMBEDDING_PROVIDER_KINDS:
        model = next(model for model, record in records.items()
                     if record.get("provider") == EMBEDDING_PROVIDER and
                     record["capabilities"]["mode"] == kind)
        with patch.object(adapters, "_call_guarded", side_effect=AssertionError("dispatch reached")):
            try:
                adapters.call(model, "prompt", no_substitution=True)
            except ValueError as error:
                assert model in str(error) and kind in str(error)
            else:
                raise AssertionError(f"chat accepted {model}")


def test_usage_bank_keeps_rerank_out_of_chat():
    records = model_catalog.all_records()
    model = next(model for model, record in records.items()
                 if record.get("provider") == EMBEDDING_PROVIDER and
                 record["capabilities"]["mode"] == "rerank")
    assert usage_bank._usage_path(EMBEDDING_PROVIDER, model, None, None) == usage_bank.PATH_RERANK
    assert usage_bank._cheapest_catalog_model(EMBEDDING_PROVIDER, usage_bank.PATH_RERANK) is None
    assert usage_bank._cheapest_catalog_model(ROBOTICS_PROVIDER, usage_bank.PATH_RERANK) is None


def test_batch_estimator_refuses_rerank_chat_endpoint():
    records = model_catalog.all_records()
    model = next(model for model, record in records.items()
                 if record.get("provider") == EMBEDDING_PROVIDER and
                 record["capabilities"]["mode"] == "rerank")
    row = {"url": CHAT_BATCH_ENDPOINT, "body": {"model": model, "messages": []}}
    try:
        submit.estimate_openai_batch_row(row)
    except ValueError as error:
        assert model in str(error) and "rerank" in str(error)
    else:
        raise AssertionError(f"batch chat accepted {model}")


if __name__ == "__main__":
    test_catalog_kind_facts_cover_vendor_models()
    test_release_estimate_excludes_non_prompt_vendor()
    test_seed_generator_names_unknown_kind()
    test_chat_refuses_non_prompt_model_before_dispatch()
    test_usage_bank_keeps_rerank_out_of_chat()
    test_batch_estimator_refuses_rerank_chat_endpoint()
