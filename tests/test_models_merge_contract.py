"""Merged catalog facts remain distinct across price classes and routing."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import json
from unittest.mock import patch

from spendguard.store.reference_data import model_catalog, pricing, request_billed_bound
from spendguard.analyze.measurement import reliability
from spendguard.platform import distribution


MERGE_PROOF_MODEL = "merged-price-proof"
MERGE_PROOF_SOURCE = "catalog merge contract fixture"
MERGE_PROOF_DATE = "2026-12-28"
MERGE_PROOF_THRESHOLD = 1
MERGE_PROOF_INPUT_RATE = 1
MERGE_PROOF_OUTPUT_RATE = 2
MERGE_PROOF_LONG_INPUT_RATE = 5
MERGE_PROOF_LONG_OUTPUT_RATE = 10
MERGE_PROOF_LONG_WRITE_RATE = 12.5
MERGE_PROOF_OUTPUT_CAP = 4
MERGE_PROOF_FREE_MODEL = "glm-4.7-flash"
MERGE_PROOF_IMAGE_MODEL = "gemini-2.5-flash-image"
MERGE_PROOF_IMAGE_UNIT_RATE = 0.039
MERGE_PROOF_RETIRED_MODEL = "claude-opus-4-0"
MERGE_PROOF_APPROVED_SUCCESSOR = "claude-opus-5-6"
MERGE_PROOF_NEW_MODEL = "claude-mythos-5-2"
MERGE_PROOF_RERANK_MODEL = "rerank-1"


def test_merged_long_prompt_has_one_price_name():
    records = model_catalog.catalog_seed_document()["models"]
    assert not any("long_context" in (record.get("price") or {}) for record in records.values())
    assert records["claude-haiku-5-5"]["price"]["long_prompt"]["rates"]["cache_write_1h"] == 1


def test_strict_bound_combines_long_prompt_and_cache_write():
    card = {"provider": "anthropic", "in_": MERGE_PROOF_INPUT_RATE,
            "out": MERGE_PROOF_OUTPUT_RATE,
            "long_prompt": {"threshold_prompt_tokens": MERGE_PROOF_THRESHOLD,
                            "counts": "input_and_cache_creation",
                            "rates": {"in_": MERGE_PROOF_LONG_INPUT_RATE,
                                      "out": MERGE_PROOF_LONG_OUTPUT_RATE,
                                      "cache_write_1h": MERGE_PROOF_LONG_WRITE_RATE},
                            "source": MERGE_PROOF_SOURCE, "verified": MERGE_PROOF_DATE}}
    request = {"model": MERGE_PROOF_MODEL,
               "messages": [{"role": "user", "content": [{"type": "text", "text": "hello",
                             "cache_control": {"type": "ephemeral", "ttl": "1h"}}]}],
               "max_tokens": MERGE_PROOF_OUTPUT_CAP}
    input_bound = len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode())
    with patch.object(request_billed_bound.pricing, "price_or_estimated_bound",
                      return_value=(card, None)):
        bound = request_billed_bound.strict_request_billed_bound(
            MERGE_PROOF_MODEL, "anthropic", request)
    assert bound >= (input_bound * MERGE_PROOF_LONG_WRITE_RATE
                     + MERGE_PROOF_OUTPUT_CAP * MERGE_PROOF_LONG_OUTPUT_RATE) / pricing.ONE_MILLION


def test_new_model_does_not_replace_approved_successor():
    records = model_catalog.catalog_seed_document()["models"]
    assert MERGE_PROOF_NEW_MODEL in records
    assert records[MERGE_PROOF_RETIRED_MODEL]["successor"]["id"] == MERGE_PROOF_APPROVED_SUCCESSOR


def test_free_model_has_known_zero_price():
    card = pricing.price(MERGE_PROOF_FREE_MODEL, provider="zai")
    assert card["in_"] == card["out"] == 0
    assert card.get("_source")
    assert pricing.realtime_cost(MERGE_PROOF_FREE_MODEL, 1, 1, provider="zai") == 0


def test_free_model_without_window_uses_bounded_release_route():
    promises = {promise.id: promise for promise in distribution.load_acceptance_promises()}
    row = next(row for row in distribution.acceptance_rows("before_publish")
               if row["route_kind"] == "metered_provider" and row["route"] == "zai")
    with patch.object(reliability, "_metered_target", return_value=MERGE_PROOF_FREE_MODEL):
        estimate = distribution.estimate_acceptance_row(row, promises[row["promise"]])
    assert estimate["max_input_tokens"] is not None
    assert estimate["max_metered_usd"] is not None
    assert estimate["model"] != "zai:" + MERGE_PROOF_FREE_MODEL
    assert "catalog input window" in estimate["model_replacement_reason"]


def test_nonchat_catalog_class_is_not_probe_target():
    record = {"provider": "voyage", "metered_id": MERGE_PROOF_RERANK_MODEL, "price": {"out": 0},
              "capabilities": {"mode": "rerank"}}
    with patch.object(model_catalog, "all_records", return_value={MERGE_PROOF_RERANK_MODEL: record}):
        assert reliability._probe_default("voyage") is None


def test_rerank_record_declares_no_generated_output():
    record = model_catalog.catalog_seed_document()["models"][MERGE_PROOF_RERANK_MODEL]
    assert record["capabilities"]["mode"] == "rerank"
    assert record["output_ceiling"] == {"value": None, "source": None}


def test_image_unit_is_not_a_token_rate():
    record = model_catalog.catalog_seed_document()["models"][MERGE_PROOF_IMAGE_MODEL]
    assert record["price"] is None
    assert record["capabilities"]["unit_not_stored"]["rates"]["output_image_usd"] == MERGE_PROOF_IMAGE_UNIT_RATE
    try:
        pricing.price(MERGE_PROOF_IMAGE_MODEL, provider="gemini")
    except pricing.PriceUnknownError:
        pass
    else:
        raise AssertionError("An image price became a token price")


if __name__ == "__main__":
    failures = []
    for case in (test_merged_long_prompt_has_one_price_name,
                 test_strict_bound_combines_long_prompt_and_cache_write,
                 test_new_model_does_not_replace_approved_successor,
                 test_free_model_has_known_zero_price,
                 test_free_model_without_window_uses_bounded_release_route,
                 test_nonchat_catalog_class_is_not_probe_target,
                 test_rerank_record_declares_no_generated_output,
                 test_image_unit_is_not_a_token_rate):
        try:
            case()
        except Exception as error:
            failures.append((case.__name__, error))
    if failures:
        raise AssertionError([(name, type(error).__name__, str(error))
                              for name, error in failures])
