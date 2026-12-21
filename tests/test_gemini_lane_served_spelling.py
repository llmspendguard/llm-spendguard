"""Lane spellings are checked against the authoritative synced subscription listing."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-gemini-spelling-")

from unittest.mock import patch
from datetime import datetime, timezone

from spendguard.generate.execution import providers
from spendguard.manage.admission.spend_refusal_error import LaneUnavailableRefusal


def test_gemini_composed_spelling_must_be_served():
    served = ["gemini-helium-high", "gemini-4-hydrogen-xhigh"]
    with patch.object(providers._reference_data_accessors, "resolve_lane_listing_model_ids", return_value=served, create=True):
        try:
            providers._compose_gemini_reasoning("gemini-3.8-flash", None)
        except LaneUnavailableRefusal as error:
            assert "gemini-3.8-flash-medium" in str(error)
            assert "gemini" in str(error)
        else:
            raise AssertionError("unserved composed id reached lane dispatch")
        for model in served:
            assert providers._compose_gemini_reasoning(model, None) == model


def test_gemini_missing_listing_refuses_with_sync_remedy():
    for listing in (None, []):
        with patch.object(providers._reference_data_accessors, "resolve_lane_listing_model_ids",
                          return_value=listing, create=True):
            try:
                providers._compose_gemini_reasoning("gemini-3.8-flash", None)
            except LaneUnavailableRefusal as error:
                assert "sync-catalog" in str(error)
                assert "listing" in str(error)
            else:
                raise AssertionError("unverified composed id reached lane dispatch")


def test_unserved_gemini_reports_catalogued_successor_without_substitution():
    from spendguard.store import reference_data
    successor = "gemini-helium-high"
    with (patch.object(providers._reference_data_accessors, "resolve_lane_listing_model_ids",
                       return_value=[successor], create=True),
          patch.object(reference_data, "model_record", return_value={"successor": {"id": successor}})):
        try:
            providers._compose_gemini_reasoning("gemini-3.8-flash", None)
        except LaneUnavailableRefusal as error:
            assert successor in str(error)
            assert "select it explicitly" in str(error)
        else:
            raise AssertionError("unserved id did not report catalogued successor")


def test_ready_gemini_candidates_resolve_to_listed_ids():
    from spendguard import lane_balance
    from spendguard.analyze import measurement
    from spendguard.platform import platform_accessors
    served = ["gemini-helium-high", "gemini-4-hydrogen-xhigh"]
    with (patch.object(measurement, "health_reds", return_value=[]),
          patch.object(platform_accessors, "resolve__last_probe_ok", return_value=(True, datetime.now(timezone.utc).isoformat())),
          patch.object(lane_balance._reference_data_accessors, "resolve_lanes", return_value=["gemini"]),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_provider", return_value="gemini"),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_model_ids", return_value=served),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_listing_model_ids", return_value=served, create=True),
          patch.object(lane_balance._reference_data_accessors, "resolve_configured_base", return_value="gemini-3.8-flash"),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_unserved_ids", return_value=[]),
          patch.object(lane_balance._execution_accessors, "resolve__lane_model_cooling", return_value=False),
          patch.object(lane_balance._execution_accessors, "resolve_provider_for", return_value="gemini")):
        candidates = lane_balance.recorded_lane_gate_judge_state("gemini-3.8-flash")[3]
        assert candidates[0][1] == sorted(served)
        for model in candidates[0][1]:
            assert providers._compose_gemini_reasoning(model, None) in served


def test_eval_judge_rejects_unserved_composed_spelling_before_lane_work():
    from spendguard import lane_balance
    from spendguard.manage.admission import admission_accessors
    with (patch.object(lane_balance._execution_accessors, "resolve_provider_for", return_value="gemini"),
          patch.object(lane_balance._execution_accessors, "resolve__lane_for", return_value=("gemini",)),
          patch.object(admission_accessors, "resolve__ready", return_value=True),
          patch.object(providers._reference_data_accessors, "resolve_lane_listing_model_ids",
                       return_value=["gemini-helium-high"], create=True),
          patch.object(lane_balance, "recorded_lane_gate_judge_state", return_value=(None, None, None, [])),
          patch.object(lane_balance._execution_accessors, "resolve_expire_judge_lane_marks") as lane_work):
        try:
            lane_balance._preflight_lane_gate_judge("gemini-3.8-flash")
        except LaneUnavailableRefusal as error:
            assert "gemini-3.8-flash-medium" in str(error)
        else:
            raise AssertionError("unserved eval judge passed admission")
        lane_work.assert_not_called()


if __name__ == "__main__":
    test_gemini_composed_spelling_must_be_served()
    test_gemini_missing_listing_refuses_with_sync_remedy()
    test_unserved_gemini_reports_catalogued_successor_without_substitution()
    test_ready_gemini_candidates_resolve_to_listed_ids()
    test_eval_judge_rejects_unserved_composed_spelling_before_lane_work()
