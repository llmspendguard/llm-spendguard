"""Offline behavior proofs for served vendor names and Gemini tier preservation."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-served-runtime-")

import warnings
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import anthropic

from spendguard.generate.execution import adapters, providers, vendor_call
from spendguard.manage.token_operations import delegate_router
from spendguard.store.reference_data import pricing, reference_data_accessors
from test_anthropic_streaming_transport import _recording_anthropic

ANTHROPIC_ALIAS = "claude-haiku-4-5"
ANTHROPIC_SERVED = "claude-haiku-4-5-20251001"
GEMINI_OLD = "gemini-3.8-flash"
GEMINI_SUCCESSOR = "gemini-helium"
GEMINI_LISTING = [f"{GEMINI_SUCCESSOR}-{tier}" for tier in ("low", "medium", "high")]
GEMINI_XHIGH_LISTING = [f"{GEMINI_SUCCESSOR}-{tier}" for tier in ("high", "xhigh")]
GEMINI_METERED = "gemini-helium"
GEMINI_OTHER_SERVED = "gemini-4-neon-medium"


def test_metered_call_sends_and_records_served_dated_identity():
    fake, wire = _recording_anthropic()
    def check(provider, model):
        assert provider == "anthropic"
        return "served" if model == ANTHROPIC_SERVED else "stale"
    with (patch.object(anthropic, "Anthropic", fake),
          patch.object(reference_data_accessors, "resolve_live_model_ids", return_value=[ANTHROPIC_SERVED]),
          patch.object(vendor_call, "served_check", side_effect=check)):
        result = adapters._call_once(f"anthropic:{ANTHROPIC_ALIAS}", "offline", max_tokens=64,
                                     _skip_lane=True)
    assert result.get("error") is None, result
    assert wire["stream_kw"]["model"] == ANTHROPIC_SERVED
    assert result["model"] == ANTHROPIC_SERVED
    assert result["cost"] is not None
    assert pricing.price(ANTHROPIC_ALIAS) == pricing.price(ANTHROPIC_SERVED)


def test_public_metered_call_resolves_same_dated_model():
    fake, wire = _recording_anthropic()
    with (patch.object(anthropic, "Anthropic", fake),
          patch.object(reference_data_accessors, "resolve_live_model_ids", return_value=[ANTHROPIC_SERVED]),
          patch.object(vendor_call, "served_check", side_effect=lambda provider, model:
                       "served" if model == ANTHROPIC_SERVED else "stale")):
        result = adapters.call(f"anthropic:{ANTHROPIC_ALIAS}", "offline", metered_only=True,
                               retries=0, intent="offline-served-name")
    assert result.get("error") is None, result
    assert result["model"] == ANTHROPIC_SERVED
    assert wire["stream_kw"]["model"] == ANTHROPIC_SERVED


def test_gemini_catalog_successor_keeps_tier_and_discloses_downgrade():
    record = {"successor": {"id": GEMINI_SUCCESSOR, "decided": "2026-12-27"}}
    with (patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=GEMINI_LISTING),
          patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[]),
          patch.object(reference_data_accessors, "resolve_lane_model_for_tier", return_value=None),
          patch.object(vendor_call, "served_check", return_value="stale"),
          patch.object(vendor_call, "served_substitute", wraps=vendor_call.served_substitute),
          patch("spendguard.store.reference_data.model_record", return_value=record),
          patch("spendguard.store.reference_data.models.facts", return_value={}),
          patch("spendguard.store.reference_data.models.add_fact")):
        reason = vendor_call.known_unserved_reason("gemini", f"{GEMINI_OLD}-xhigh", target_lane="gemini")
        used, notice = vendor_call.resolve_unserved_model(
            "gemini", f"{GEMINI_OLD}-xhigh", reason=reason, target_lane="gemini")
    assert reason == "not_served_on_lane"
    assert used == f"{GEMINI_SUCCESSOR}-high"
    assert notice["model_used"] == used
    assert "xhigh" in notice["basis"] and "high" in notice["basis"]


def test_gemini_catalog_successor_keeps_xhigh_when_listed():
    record = {"successor": {"id": GEMINI_SUCCESSOR, "decided": "2026-12-27"}}
    with (patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=GEMINI_XHIGH_LISTING),
          patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[]),
          patch.object(reference_data_accessors, "resolve_lane_model_for_tier", return_value=None),
          patch("spendguard.store.reference_data.model_record", return_value=record),
          patch("spendguard.store.reference_data.models.facts", return_value={}),
          patch("spendguard.store.reference_data.models.add_fact")):
        used, notice = vendor_call.resolve_unserved_model(
            "gemini", f"{GEMINI_OLD}-xhigh", reason="not_served_on_lane", target_lane="gemini")
    assert used == f"{GEMINI_SUCCESSOR}-xhigh"
    assert notice["model_used"] == used


def test_gemini_composer_prefers_requested_and_nearest_lower_tier():
    assert providers._compose_gemini_reasoning(GEMINI_SUCCESSOR, "high", listing=GEMINI_LISTING) == f"{GEMINI_SUCCESSOR}-high"
    assert providers._compose_gemini_reasoning(GEMINI_SUCCESSOR, "xhigh", listing=GEMINI_LISTING) == f"{GEMINI_SUCCESSOR}-high"


def test_metered_gemini_lane_name_uses_catalog_api_name():
    with (patch.object(adapters.config, "api_key", return_value="offline"),
          patch.object(vendor_call, "served_check", return_value="stale"),
          patch.object(vendor_call, "closest_served", return_value=(None, []))):
        result = adapters._call_once("gemini:gemini-helium-high", "offline", max_tokens=64, _skip_lane=True)
    assert result["model"] == GEMINI_METERED, result
    assert result["error_type"] == "StaleModelId", result


def test_public_metered_gemini_call_uses_api_name_and_tier():
    sent = []
    def fake_metered(model, *args, **kwargs):
        sent.append((model, kwargs.get("reasoning")))
        return {"provider": "gemini", "model": model.split(":", 1)[-1], "text": "offline",
                "in_tok": 1, "out_tok": 1, "cost": 0.0, "finish_reason": "stop",
                "executor": "api", "error": None}
    with (patch.object(adapters, "_call_once", side_effect=fake_metered),
          patch.object(vendor_call, "served_check", return_value="served"),
          patch.object(reference_data_accessors, "resolve_live_model_ids", return_value=[GEMINI_METERED])):
        result = adapters.call("gemini:gemini-helium-high", "offline", metered_only=True,
                               no_substitution=True, retries=0, intent="offline-served-name")
    assert result.get("error") is None, result
    assert sent == [(f"gemini:{GEMINI_METERED}", "high")]


def test_one_shot_gemini_lane_uses_recorded_successor_with_notice():
    sent = []
    lane = SimpleNamespace(TIMEOUT_S=60, run_prompt=lambda *args, **kwargs:
                           sent.append(kwargs["model"]) or {"text": "offline", "error": None, "in_tok": 1, "out_tok": 1})
    with (patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=GEMINI_LISTING),
          patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[]),
          patch.object(reference_data_accessors, "resolve_lane_model_for_tier", return_value=None),
          patch.object(vendor_call, "served_check", return_value="stale"),
          patch("spendguard.store.reference_data.model_record", return_value={}),
          patch("spendguard.store.reference_data.models.facts",
                return_value={"served_substitute": (f"{GEMINI_SUCCESSOR}-high", 0.9,
                                                    "recorded choice :: capability match")}),
          patch("spendguard.store.reference_data.models.add_fact"),
          patch.object(adapters, "_executor", return_value="gemini"),
          patch.object(adapters, "_lane_for", return_value=("gemini", lane)),
          patch.object(adapters, "_lane_cooling", return_value=False),
          patch.object(adapters, "_lane_too_big", return_value=False)):
        result = adapters.call(f"gemini:{GEMINI_OLD}-high", "offline", max_tokens=64,
                               retries=0, intent="offline-served-name", no_metered_fallback=True)
    assert result.get("error") is None, result
    assert sent == [f"{GEMINI_SUCCESSOR}-high"]
    assert result["substitution_notice"]["model_used"] == sent[0]


def test_agentic_route_estimate_uses_served_same_vendor_model():
    classification = {"provider": "gemini", "kind": "agentic"}
    spec = {"provider": "gemini", "agentic": True, "exec": "agy"}
    with (patch.object(vendor_call, "_warned_successor_pairs", set()),
          patch.object(delegate_router, "_model_for_plan", return_value=f"{GEMINI_OLD}-xhigh"),
          patch.object(delegate_router.lane_registry, "lane_spec", return_value=spec),
          patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=GEMINI_LISTING),
          patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[]),
          patch.object(reference_data_accessors, "resolve_lane_model_for_tier", return_value=None),
          patch.object(vendor_call, "served_check", return_value="stale"),
          patch("spendguard.store.reference_data.model_record", return_value={}),
          patch("spendguard.store.reference_data.models.facts",
                return_value={"served_substitute": (f"{GEMINI_SUCCESSOR}-high", 0.9,
                                                    "recorded choice :: capability match")}),
          patch("spendguard.store.reference_data.models.add_fact"),
          patch.object(delegate_router, "_estimated_tokens", return_value=(10, 5, "fixture")),
          patch.object(delegate_router.pricing, "realtime_cost", return_value=0.0),
          patch.object(delegate_router, "_measured_claude_overage_ratio", return_value=None)):
        with warnings.catch_warnings(record=True) as observed:
            warnings.simplefilter("always")
            result = delegate_router._estimate_route("offline", None, classification, "fixture")
    assert result["model"] == f"{GEMINI_SUCCESSOR}-high", result
    assert result["substitution_notice"]["requested_model"] == f"{GEMINI_OLD}-xhigh"
    assert "xhigh" in result["substitution_notice"]["basis"]
    assert observed


def test_agentic_delegate_passes_served_model_to_executor():
    classification = {"provider": "gemini", "kind": "agentic", "self_contained": True, "route": "provider_agent"}
    seen = []
    with (patch.object(delegate_router, "classify_task", return_value=classification),
          patch.object(delegate_router, "delegation_lanes_ready", return_value={"ready": ["gemini"]}),
          patch.object(delegate_router, "_model_for_plan", return_value=f"{GEMINI_OLD}-xhigh"),
          patch.object(delegate_router.lane_registry, "lane_spec", return_value={"provider": "gemini", "agentic": True, "exec": "agy"}),
          patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=GEMINI_LISTING),
          patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[]),
          patch.object(reference_data_accessors, "resolve_lane_model_for_tier", return_value=None),
          patch.object(vendor_call, "served_check", return_value="stale"),
          patch("spendguard.store.reference_data.model_record", return_value={}),
          patch("spendguard.models.facts",
                return_value={"served_substitute": (f"{GEMINI_SUCCESSOR}-high", 0.9,
                                                    "recorded choice :: capability match")}),
          patch("spendguard.models.add_fact"),
          patch.object(delegate_router, "_estimated_tokens", return_value=(10, 5, "fixture")),
          patch.object(delegate_router.pricing, "realtime_cost", return_value=0.0),
          patch.object(delegate_router, "_measured_claude_overage_ratio", return_value=None),
          patch.object(delegate_router, "_worktree_state", return_value=(None, set())),
          patch.object(delegate_router, "_route_agentic", side_effect=lambda plan, prompt, model, *args, **kwargs:
                       seen.append((plan, model)) or {"status": "success", "worktree": {"changed_files": []}}),
          patch.object(delegate_router, "_assemble_delegate_execution_result", side_effect=lambda execution, **kwargs: kwargs["result"]),
          patch.object(delegate_router.config, "intent_cap", return_value=None)):
        with tempfile.TemporaryDirectory() as directory:
            result = delegate_router.delegate_task("offline", provider="gemini", execute=True, cwd=directory)
    assert seen == [("gemini", f"{GEMINI_SUCCESSOR}-high")]
    assert result["substitution_notice"]["model_used"] == seen[0][1]


def test_gemini_uncatalogued_successor_uses_recorded_live_choice():
    served = f"{GEMINI_SUCCESSOR}-medium"
    other_served = GEMINI_OTHER_SERVED
    with (patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=[other_served, served]),
          patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[]),
          patch.object(reference_data_accessors, "resolve_lane_model_for_tier", return_value=None),
          patch("spendguard.store.reference_data.model_record", return_value={}),
          patch("spendguard.store.reference_data.models.facts", return_value={"served_substitute": (served, 0.9, "recorded choice :: capability match")})):
        used, notice = vendor_call.resolve_unserved_model(
            "gemini", f"{GEMINI_OLD}-high", reason="not_served_on_lane", target_lane="gemini")
    assert used == served
    assert notice["model_used"] == served
    assert "high" in notice["basis"] and "medium" in notice["basis"]


def test_named_vendor_stays_named_when_successor_is_unavailable():
    with (patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=[]),
          patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[]),
          patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=[]),
          patch("spendguard.store.reference_data.models.facts", return_value={}),
          patch("spendguard.store.reference_data.model_record", return_value={})):
        used, notice = vendor_call.resolve_unserved_model(
            "gemini", GEMINI_OLD, reason="not_served_on_lane", target_lane="gemini")
    assert used == GEMINI_OLD
    assert notice["requested_model"] == GEMINI_OLD and notice["model_used"] == GEMINI_OLD
    assert notice["reason"] == "not_served_on_lane"


if __name__ == "__main__":
    test_metered_call_sends_and_records_served_dated_identity()
    test_public_metered_call_resolves_same_dated_model()
    test_gemini_catalog_successor_keeps_tier_and_discloses_downgrade()
    test_gemini_catalog_successor_keeps_xhigh_when_listed()
    test_gemini_composer_prefers_requested_and_nearest_lower_tier()
    test_metered_gemini_lane_name_uses_catalog_api_name()
    test_public_metered_gemini_call_uses_api_name_and_tier()
    test_one_shot_gemini_lane_uses_recorded_successor_with_notice()
    test_agentic_route_estimate_uses_served_same_vendor_model()
    test_agentic_delegate_passes_served_model_to_executor()
    test_gemini_uncatalogued_successor_uses_recorded_live_choice()
    test_named_vendor_stays_named_when_successor_is_unavailable()
