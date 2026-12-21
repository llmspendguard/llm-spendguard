"""Catalog effort defaults carry their evidence and reasoning observations remain visible."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-catalog-effort-evidence-")

from spendguard.store.reference_data import model_catalog, models

MODEL_ID = "fixture-model"
DEFAULT_EFFORT = "medium"
EVIDENCE_BASIS = "fixture observation"


def test_catalog_default_effort_requires_value_and_basis():
    document = {"models": {MODEL_ID: {"id": MODEL_ID, "provider": "fixture", "reasoning": {
        "default_effort": {"value": DEFAULT_EFFORT, "basis": EVIDENCE_BASIS}}}}}
    with model_catalog.catalog_source_override(document):
        assert model_catalog.model_default_effort_fact(MODEL_ID) == {
            "value": DEFAULT_EFFORT, "basis": EVIDENCE_BASIS}
        assert model_catalog.model_default_effort_fact("unknown") is None


def test_luna_default_reasoning_has_observation_basis():
    record = model_catalog.model_record("gpt-6-luna")
    assert record["reasoning"]["reasons_by_default"] is True
    assert record["reasoning"]["reasons_by_default_basis"]
    assert models.reasons_by_default("gpt-6-luna") is True


if __name__ == "__main__":
    test_catalog_default_effort_requires_value_and_basis()
    test_luna_default_reasoning_has_observation_basis()
