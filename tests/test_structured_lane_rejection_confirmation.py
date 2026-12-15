"""Structured lane rejection confirmation and recovery, using an isolated ledger."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-structured-lane-rejection-confirmation-")
import os
import tempfile

os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="sg-confirm-"))

from spendguard import lane_servability as servability
from spendguard.store.reference_data import reference_data_accessors as catalog
from spendguard.generate.execution import execution_accessors

lane, model = "confirmation-test-lane", "confirmation-test-model"
code = next(iter(execution_accessors.UNSERVABLE_MODEL_ERROR_CODES))
result = {"error_code": code}
assert servability.record_structured_lane_rejection(lane, model, result), "structured rejection did not mark"
assert model in catalog.resolve_lane_unserved_ids(lane), "confirmed misses did not mark unserved"
print("PASS structured rejection confirmation")

from types import SimpleNamespace
from spendguard.store.call_corpus import call_corpus_accessors as corpus

servability._resolve_servability_lane_module = lambda _lane: SimpleNamespace(
    run_prompt=lambda *args, **kwargs: {"text": "ok"})
recovered = servability.reprobe_rejected(lane)
assert model in recovered["recovered"]
assert model not in (catalog.resolve_lane_unserved_ids(lane) or [])
outcomes = corpus.resolve_calls_lane_model_outcomes(lane)
assert outcomes[model]["by_outcome"].get("ok", 0) >= 1, "recovery missing ledger row"
assert outcomes[model]["by_outcome"].get("gate_refused", 0) >= 1, "mark missing ledger row"
print("PASS recovery clears mark and records evidence")
