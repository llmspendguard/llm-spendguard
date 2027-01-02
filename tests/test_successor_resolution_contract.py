"""Successor resolution honors catalog and stale servability facts."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-successor-resolution-")

import warnings
import io
from unittest.mock import patch
from contextlib import redirect_stderr

from spendguard import vendor_call
from spendguard.store.reference_data import reference_data_accessors

REQUESTED = "gpt-5-nano"
SUCCESSOR = "gpt-6-luna"
VENDOR = "openai"


def test_forced_catalog_successor_discloses_rate_and_warns_once():
    with patch.object(vendor_call, "served_check", return_value="served"), \
         patch.object(reference_data_accessors, "resolve_live_model_ids", return_value=[REQUESTED, SUCCESSOR]), \
         patch.object(vendor_call, "_warned_successor_pairs", set()), \
         warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        model, notice = vendor_call.resolve_unserved_model(VENDOR, REQUESTED, reason="model_not_found")
        vendor_call.warn_successor_substitution(notice)
        vendor_call.warn_successor_substitution(notice)
    assert model == SUCCESSOR
    assert notice["requested_model"] == REQUESTED and notice["model_used"] == SUCCESSOR
    assert notice["reason"] == "model_not_found" and notice["basis"]
    assert notice["price_delta_per_mtok"] is not None
    assert len([warning for warning in caught if warning.category is UserWarning]) == 1


def test_promoted_successor_warning_reaches_caller_without_aborting():
    notice = {"requested_model": REQUESTED, "model_used": SUCCESSOR,
              "reason": "retired", "basis": "catalog", "price_delta_per_mtok": None}
    output = io.StringIO()
    with patch.object(vendor_call, "_warned_successor_pairs", set()), \
         warnings.catch_warnings(), redirect_stderr(output):
        warnings.simplefilter("error", UserWarning)
        vendor_call.warn_successor_substitution(notice)
    assert REQUESTED in output.getvalue() and SUCCESSOR in output.getvalue()


def test_structured_missing_model_result():
    assert vendor_call.is_model_not_found_result({"error_code": "model_not_found"})
    assert vendor_call.is_model_not_found_result({"provider_error": '{"code":"model_not_found"}'})
    assert vendor_call.is_model_not_found_result({"provider_error": {"error": {"code": "unsupported_model"}}})
    assert vendor_call.is_model_not_found_result({"error_code": "unsupported-model"})
    assert not vendor_call.is_model_not_found_result({"error": "model_not_found"})


def test_retired_successor_overrides_stale_live_listing():
    with patch.object(vendor_call, "served_check", return_value="served"), \
         patch.object(reference_data_accessors, "resolve_live_model_ids", return_value=[REQUESTED]):
        model, notice = vendor_call.resolve_unserved_model(VENDOR, REQUESTED, reason="model_not_found")
    assert model == SUCCESSOR
    assert notice["requested_model"] == REQUESTED
    assert notice["model_used"] == SUCCESSOR


def test_lane_unserved_fact_is_path_specific():
    lane = "codex"
    with patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=[SUCCESSOR]), \
         patch.object(vendor_call, "served_check", return_value="served"):
        assert vendor_call.known_unserved_reason(VENDOR, SUCCESSOR, lane) == "not_served_on_lane"
        assert vendor_call.known_unserved_reason(VENDOR, SUCCESSOR) is None


if __name__ == "__main__":
    test_forced_catalog_successor_discloses_rate_and_warns_once()
    test_promoted_successor_warning_reaches_caller_without_aborting()
    test_structured_missing_model_result()
    test_retired_successor_overrides_stale_live_listing()
    test_lane_unserved_fact_is_path_specific()
