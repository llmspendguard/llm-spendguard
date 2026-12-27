"""The subscription listing reconciles prior lane evidence without live calls."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-agy-catalog-reconcile-")

from unittest.mock import patch
import datetime
import json
import tempfile
import time
from pathlib import Path
from _private_module_time import private_module_time

from spendguard import catalog, lane_servability

AGY_TEST_DEADLINE_SECONDS = 10
AGY_TEST_STALE_AGE_MULTIPLIER = 2
AGY_TEST_OUTPUT_TOKENS = 64


def test_agy_catalog_listing_reconciles_and_preserves_marks():
    old = "gemini-3.8-flash"
    served = ["gemini-helium-high", "gemini-4-hydrogen-low"]
    lane_servability.audit_merge_lane_marks("gemini", [old], [])
    with patch.object(catalog.config, "api_key", return_value=""), \
         patch.object(catalog._execution_accessors, "resolve_model_ids", return_value=served):
        catalog.pull_live_catalog()
        assert set(catalog.lane_model_ids("gemini")) == set(served)
        assert set(catalog.lane_listing_model_ids("gemini")) == set(served)
        assert old in catalog.lane_unserved_ids("gemini")
        assert "gemini-3.8-flash-high" in catalog.lane_unserved_ids("gemini")
        with patch.object(catalog._execution_accessors, "resolve_model_ids", return_value=[]):
            catalog.pull_live_catalog()
        assert old in catalog.lane_unserved_ids("gemini")
        assert set(catalog.lane_model_ids("gemini")) == set(served)
        assert set(catalog.lane_listing_model_ids("gemini")) == set(served)
        with patch.object(catalog._execution_accessors, "resolve_model_ids", return_value=[old]):
            catalog.pull_live_catalog()
        assert old not in (catalog.lane_unserved_ids("gemini") or [])
        assert set(served).issubset(set(catalog.lane_unserved_ids("gemini")))


def test_agy_listing_stale_legacy_and_failed_refresh_remain_unverified():
    with tempfile.TemporaryDirectory() as directory:
        cache = Path(directory) / "catalog.json"
        now = datetime.datetime.now(datetime.timezone.utc)
        stale = (now - datetime.timedelta(hours=catalog.DEFAULT_REFRESH_HOURS * AGY_TEST_STALE_AGE_MULTIPLIER)).isoformat()
        data = {"_fetched": now.isoformat(), "lane_listing": {"gemini": ["gemini-example-high"]},
                "lane_listing_fetched": {"gemini": stale}}
        cache.write_text(json.dumps(data))
        with (patch.object(catalog, "CATALOG_CACHE", str(cache)),
              patch.object(catalog.config, "api_key", return_value=""),
              patch.object(catalog._execution_accessors, "resolve_model_ids", return_value=[])):
            catalog._CACHE_MEM["mtime"] = None
            assert catalog.lane_listing_model_ids("gemini") is None
            catalog.pull_live_catalog()
            assert catalog.lane_listing_model_ids("gemini") is None
            data.pop("lane_listing_fetched")
            cache.write_text(json.dumps(data))
            catalog._CACHE_MEM["mtime"] = None
            assert catalog.lane_listing_model_ids("gemini") is None


def test_agy_listing_refresh_request_is_bounded_and_retained_on_failure():
    with tempfile.TemporaryDirectory() as directory:
        marker = Path(directory) / "refresh.request"
        cache = Path(directory) / "catalog.json"
        with (patch.object(catalog, "CATALOG_CACHE", str(cache)),
              patch.object(catalog, "LANE_LISTING_REFRESH_REQUEST", marker),
              patch.object(catalog, "time", private_module_time(catalog, monotonic=lambda: clock_now)),
              patch.object(catalog._execution_accessors, "resolve_model_ids", return_value=[]) as fetch):
            clock_now = time.monotonic()
            catalog._CACHE_MEM["mtime"] = None
            catalog.request_lane_listing_refresh()
            assert marker.exists()
            assert catalog.maintain_requested_lane_listing(deadline_at=clock_now - 1)["status"] == "deferred"
            assert not fetch.called
            assert catalog.maintain_requested_lane_listing(deadline_at=clock_now + AGY_TEST_DEADLINE_SECONDS)["status"] == "deferred"
            assert marker.exists()
            fetch.return_value = ["gemini-example-high"]
            assert catalog.maintain_requested_lane_listing(deadline_at=clock_now + AGY_TEST_DEADLINE_SECONDS)["status"] == "complete"
            assert not marker.exists()
            assert catalog.lane_listing_model_ids("gemini") == fetch.return_value


def test_agy_refresh_clears_listed_marks_and_composes_dispatch():
    from types import SimpleNamespace
    from spendguard import adapters
    from spendguard.generate.execution import providers
    from spendguard.store import call_corpus

    model = "gemini-example-high"
    absent = "gemini-absent-high"
    previously_served = "gemini-previous-high"
    with tempfile.TemporaryDirectory() as directory:
        with (patch.object(catalog, "CATALOG_CACHE", str(Path(directory) / "catalog.json")),
              patch.object(catalog, "LANE_LISTING_REFRESH_REQUEST", Path(directory) / "refresh.request"),
              patch.object(catalog, "time", private_module_time(catalog, monotonic=lambda: clock_now)),
              patch.object(catalog._execution_accessors, "resolve_model_ids", return_value=[]) as fetch,
              patch.object(call_corpus, "resolve_calls_record_call") as audit):
            clock_now = time.monotonic()
            catalog._CACHE_MEM["mtime"] = None
            lane_servability.audit_merge_lane_marks("gemini", [previously_served], [model, absent])
            stale = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
                hours=catalog.DEFAULT_REFRESH_HOURS * AGY_TEST_STALE_AGE_MULTIPLIER)).isoformat()
            catalog.config.update_json(catalog.CATALOG_CACHE, lambda data: {
                **data, "lane_listing": {"gemini": [model]}, "lane_listing_fetched": {"gemini": stale}})
            catalog._CACHE_MEM["mtime"] = None
            assert catalog.lane_listing_model_ids("gemini") is None
            catalog.request_lane_listing_refresh()
            catalog.maintain_requested_lane_listing(deadline_at=clock_now + AGY_TEST_DEADLINE_SECONDS)
            assert set(catalog.lane_unserved_ids("gemini")) == {model, absent}
            fetch.return_value = [model]
            catalog.maintain_requested_lane_listing(deadline_at=clock_now + AGY_TEST_DEADLINE_SECONDS)
            assert model not in catalog.lane_unserved_ids("gemini")
            assert absent in catalog.lane_unserved_ids("gemini")
            assert previously_served in catalog.lane_unserved_ids("gemini")
            clears = [call.kwargs for call in audit.call_args_list
                      if call.kwargs.get("intent") == "spendguard:lane-unserved-cleared"]
            assert any(event["model"] == model and "listing" in event["disposition_reason"] for event in clears)
            assert providers._compose_gemini_reasoning(model, None) == model
            calls = []
            lane = SimpleNamespace(TIMEOUT_S=AGY_TEST_DEADLINE_SECONDS,
                                   run_prompt=lambda *args, **kwargs: calls.append(kwargs["model"]) or
                                   {"text": "ok", "error": None})
            with (patch.object(adapters, "_lane_for", return_value=("gemini", lane)),
                  patch.object(adapters, "_lane_cooling", return_value=False)):
                adapters._call_once(f"gemini:{model}", "hello", max_tokens=AGY_TEST_OUTPUT_TOKENS)
            assert calls == [model]


def test_queue_maintenance_runs_requested_listing_refresh():
    from spendguard.manage.token_operations import lane_queue
    from spendguard.store import reference_data

    def run_listing_operation(name, operation):
        return operation() if name == "lane_listing_refresh" else {"status": "complete"}

    with (patch.object(lane_queue, "_acquire_drain_lock", return_value=1),
          patch.object(lane_queue, "time", private_module_time(lane_queue, monotonic=lambda: clock_now)),
          patch.object(lane_queue, "_release_drain_lock"),
          patch.object(lane_queue, "_acquire_queue_file_lock", return_value=None),
          patch.object(lane_queue, "read_background_maintenance_status", return_value={}),
          patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_listing_operation),
          patch.object(lane_queue, "maintain_ledger_space_report"),
          patch.object(reference_data, "maintain_requested_lane_listing", return_value={"status": "complete"}) as refresh):
        clock_now = time.monotonic()
        deadline = clock_now + AGY_TEST_DEADLINE_SECONDS
        assert lane_queue._run_queue_background_maintenance_locked(deadline_at=deadline) == []
        refresh.assert_called_once_with(deadline_at=deadline)


if __name__ == "__main__":
    test_agy_catalog_listing_reconciles_and_preserves_marks()
    test_agy_listing_stale_legacy_and_failed_refresh_remain_unverified()
    test_agy_listing_refresh_request_is_bounded_and_retained_on_failure()
    test_agy_refresh_clears_listed_marks_and_composes_dispatch()
    test_queue_maintenance_runs_requested_listing_refresh()
