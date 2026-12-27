"""A stale listing cannot erase newer evidence; probe maintenance failures remain visible."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-listing-chronology-")

import datetime
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.analyze.measurement import lane_servability
from spendguard.store.reference_data import catalog, reference_data_accessors
from spendguard.store.call_corpus import call_corpus_accessors

LANE = "fixture-lane"
MODEL = "fixture-model"
SECOND_MODEL = "fixture-second-model"
OBSERVATION_DISTANCE = datetime.timedelta(days=1)
INVALID_MARK_STAMP = 1


def test_listing_keeps_newer_rejection_and_clears_older_one():
    now = datetime.datetime.now(datetime.timezone.utc)
    for mark_stamp, should_remain in (((now + OBSERVATION_DISTANCE).isoformat(), True),
                                      ((now - OBSERVATION_DISTANCE).isoformat(), False),
                                      (INVALID_MARK_STAMP, True)):
        with tempfile.TemporaryDirectory(prefix="sg-listing-order-") as directory:
            cache = Path(directory) / "catalog.json"
            cache.write_text(json.dumps({
                "lane_unserved": {LANE: [MODEL]},
                "lane_unserved_since": {LANE: {MODEL: mark_stamp}},
            }))
            with (patch.object(catalog, "CATALOG_CACHE", str(cache)),
                  patch.object(catalog, "_CACHE_MEM", {"mtime": None, "data": None}),
                  patch("spendguard.store.call_corpus.resolve_calls_record_call")):
                catalog.reconcile_lane_listing_marks(LANE, [MODEL])
                assert (MODEL in (catalog.lane_unserved_ids(LANE) or [])) is should_remain
                assert (MODEL in (catalog.lane_model_ids(LANE) or [])) is not should_remain


def test_reprobe_returns_success_evidence_when_cleanup_fails():
    answer = SimpleNamespace(run_prompt=lambda *args, **kwargs: {"text": "answer"})
    with (patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=[MODEL, SECOND_MODEL]),
          patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[]),
          patch.object(lane_servability, "_resolve_servability_lane_module", return_value=answer),
          patch.object(lane_servability, "_servability_provider_lanes", return_value={LANE: "fixture-provider"}),
          patch("spendguard.manage.token_operations.resolve_acquire_explicit_lane"),
          patch("spendguard.manage.token_operations.resolve_release_explicit_lane"),
          patch.object(call_corpus_accessors, "resolve_calls_record_call"),
          patch.object(lane_servability, "audit_merge_lane_marks", side_effect=OSError("catalog unavailable"))):
        result = lane_servability.reprobe_rejected(LANE)
    assert result["probed"] == 2
    assert result["recovered"] == []
    assert set(result["observed_success"]) == {MODEL, SECOND_MODEL}
    assert result["maintenance_gaps"][0]["error_class"] == "OSError"


def test_reprobe_continues_after_one_success_row_fails():
    answer = SimpleNamespace(run_prompt=lambda *args, **kwargs: {"text": "answer"})
    recorded = []
    def record_probe_success(**kwargs):
        if kwargs["model"] == MODEL:
            raise OSError("call row unavailable")
        recorded.append(kwargs["model"])

    with (patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=[MODEL, SECOND_MODEL]),
          patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[]),
          patch.object(lane_servability, "_resolve_servability_lane_module", return_value=answer),
          patch.object(lane_servability, "_servability_provider_lanes", return_value={LANE: "fixture-provider"}),
          patch("spendguard.manage.token_operations.resolve_acquire_explicit_lane"),
          patch("spendguard.manage.token_operations.resolve_release_explicit_lane"),
          patch.object(call_corpus_accessors, "resolve_calls_record_call", side_effect=record_probe_success),
          patch.object(lane_servability, "audit_merge_lane_marks") as audit,
          patch("spendguard.analyze.measurement.reliability.note_lane_model_ok")):
        result = lane_servability.reprobe_rejected(LANE)
    assert result["probed"] == 2
    assert set(result["observed_success"]) == {MODEL, SECOND_MODEL}
    assert result["still"] == [MODEL]
    assert result["recovered"] == [SECOND_MODEL]
    assert recorded == [SECOND_MODEL]
    assert result["maintenance_gaps"][0]["step"] == "record_success"
    assert audit.call_args.args[2] == [MODEL]


if __name__ == "__main__":
    test_listing_keeps_newer_rejection_and_clears_older_one()
    test_reprobe_returns_success_evidence_when_cleanup_fails()
    test_reprobe_continues_after_one_success_row_fails()
