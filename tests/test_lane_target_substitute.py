"""Substitutes must be served by the selected target, including cached facts."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-lane-target-substitute-")

from unittest.mock import patch
from contextlib import nullcontext
from spendguard.generate.execution import vendor_call
from spendguard.generate.execution import execution_accessors
from spendguard.manage.admission import admission_accessors
from spendguard.store.call_corpus import call_corpus_accessors
from spendguard.store import reference_data
from spendguard.store.reference_data import reference_data_accessors
from spendguard import models

REQUESTED = "retired-example"
SUCCESSOR = "served-successor"
METERED_ONLY = "metered-only"
LANE = "example-lane"
PROVIDER = "example-provider"


def test_lane_target_cached_substitute_and_successor():
    facts = {"served_substitute": (METERED_ONLY, 0.9, "agentic :: old", False)}
    written = []
    with patch.object(vendor_call, "served_check", return_value="stale"), \
         patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[SUCCESSOR]), \
         patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=[]), \
         patch.object(reference_data_accessors, "resolve_live_model_ids", return_value=[METERED_ONLY]), \
         patch.object(reference_data, "model_record", return_value={"successor": {"id": SUCCESSOR}}), \
         patch.object(models, "facts", return_value=facts), \
         patch.object(models, "add_fact", side_effect=lambda *args, **kwargs: written.append((args, kwargs))):
        picked, reason = vendor_call.served_substitute(PROVIDER, REQUESTED, target_lane=LANE)
    assert picked == SUCCESSOR
    assert METERED_ONLY in reason and LANE in reason
    assert written and METERED_ONLY in written[-1][1]["source"]


def test_catalog_successor_overrides_cached_no_substitute():
    facts = {"served_substitute": ("", 0.9, "agentic :: no match", False)}
    with patch.object(vendor_call, "served_check", return_value="stale"), \
         patch.object(reference_data_accessors, "resolve_live_model_ids", return_value=[SUCCESSOR]), \
         patch.object(reference_data, "model_record", return_value={"successor": {"id": SUCCESSOR}}), \
         patch.object(models, "facts", return_value=facts), \
         patch.object(models, "add_fact"):
        picked, _ = vendor_call.served_substitute(PROVIDER, REQUESTED)
    assert picked == SUCCESSOR


def test_lane_target_constrains_agentic_decision():
    calls = []
    written = []
    def decide(*args, **kwargs):
        calls.append(args[1])
        return {"text": '{"id": "metered-only", "reason": "invented choice"}', "error": None}

    with patch.object(vendor_call, "served_check", return_value="stale"), \
         patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[SUCCESSOR]), \
         patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=[]), \
         patch.object(reference_data_accessors, "resolve_live_model_ids", return_value=[METERED_ONLY]), \
         patch.object(reference_data, "model_record", return_value={}), \
         patch.object(models, "facts", return_value={}), \
         patch.object(models, "add_fact", side_effect=lambda *args, **kwargs: written.append(args)), \
         patch.object(admission_accessors, "resolve_ready_meta_model", return_value=PROVIDER), \
         patch.object(execution_accessors, "resolve_call", side_effect=decide), \
         patch.object(call_corpus_accessors, "resolve_calls_context", return_value=nullcontext()):
        picked, _ = vendor_call.served_substitute(PROVIDER, REQUESTED, target_lane=LANE)
    assert picked == REQUESTED and not written
    assert SUCCESSOR in calls[0] and METERED_ONLY not in calls[0]


if __name__ == "__main__":
    test_lane_target_cached_substitute_and_successor()
    test_catalog_successor_overrides_cached_no_substitute()
    test_lane_target_constrains_agentic_decision()
