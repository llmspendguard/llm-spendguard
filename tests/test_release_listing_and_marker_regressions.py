"""Release checks use current plan facts and an exactly copied, readable end marker."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-release-listing-marker-")

from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import math
import sys
import threading
import traceback
from types import SimpleNamespace
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.analyze.measurement import lane_servability, model_route_report, reliability
from spendguard.generate.execution import execution_accessors, vendor_call
from spendguard.manage.admission import LaneUnavailableRefusal
from spendguard.platform import distribution
from spendguard.store import reference_data
from spendguard.store.reference_data import catalog
from spendguard.store.reference_data import reference_data_accessors as references

LISTING_OLD_MODEL = "listing-proof-old"
LISTING_NEW_MODEL = "listing-proof-new"
LISTING_GENERIC_LANE = "listing-proof-lane"
LISTING_GENERIC_VENDOR = "listing-proof-vendor"
LISTING_TIMEOUT_SECONDS = 5
LISTING_MARK_TTL_HOURS = 2
LISTING_OVERLAPPING_CHECK_COUNT = 2
END_MARKER_PROOF_CHARACTERS = 400_000
END_MARKER_REQUIRED_BITS = 40


def test_release_check_sends_listed_successor_after_mark_ttl():
    """Exercise persisted expiry before the release check, with no mocked mark resolver."""
    lane, vendor = "gemini", "gemini"
    listed = LISTING_NEW_MODEL + "-medium"
    expired = (datetime.now(timezone.utc) - timedelta(hours=LISTING_MARK_TTL_HOURS * 2)).isoformat()
    row = {"id": "listing-proof", "route": lane, "route_kind": "plan_lane", "promise": "route-answers"}
    promise = SimpleNamespace(estimate={"calls": 1, "input_tokens": 1, "output_tokens": 1, "seconds": 1})
    lane_servability.audit_merge_lane_marks(lane, [], [LISTING_OLD_MODEL])

    def age_release_requested_mark(data):
        data["lane_unserved_since"][lane][LISTING_OLD_MODEL] = expired
        return data

    catalog.config.update_json(catalog.CATALOG_CACHE, age_release_requested_mark)
    catalog._CACHE_MEM["mtime"] = None
    read_marks = reference_data.resolve_lane_unserved_mark_times
    both_have_read = threading.Barrier(LISTING_OVERLAPPING_CHECK_COUNT)

    def read_same_release_mark_snapshot(requested_lane):
        snapshot = read_marks(requested_lane)
        both_have_read.wait(timeout=scaled_test_hang_guard_seconds())
        return snapshot

    def expire_then_send_release_check():
        lane_servability.expire_lane_unserved_marks(lane)
        estimate = distribution.estimate_acceptance_row(row, promise)
        result, unavailable = reliability._call_acceptance_route(
            {**row, "arguments": {"timeout_s": LISTING_TIMEOUT_SECONDS}}, "question")
        return estimate, result, unavailable

    try:
        with (patch.object(references, "resolve_lane_listing_model_ids", return_value=[listed]),
              patch.object(reference_data, "resolve_lane_unserved_mark_times", side_effect=read_same_release_mark_snapshot),
              patch.object(lane_servability, "_int_cfg", return_value=LISTING_MARK_TTL_HOURS),
              patch.object(reference_data, "lane_spec", return_value={"provider": vendor}),
              patch.object(reference_data, "route_lane_base", return_value=LISTING_OLD_MODEL),
              patch.object(reference_data, "model_record", return_value={"successor": {"id": LISTING_NEW_MODEL}}),
              patch.object(references, "resolve_lane_model_ids", return_value=[]),
              patch.object(references, "resolve_lane_model_for_tier", return_value=None),
              patch.object(reliability.config, "shed_lanes", return_value=set()),
              patch.object(reference_data, "realtime_cost", return_value=0),
              patch.object(reliability._execution_accessors, "resolve_call",
                           return_value={"text": "ok", "executor": lane}) as send):
            with ThreadPoolExecutor(max_workers=LISTING_OVERLAPPING_CHECK_COUNT) as pool:
                pending = [pool.submit(expire_then_send_release_check) for _ in range(LISTING_OVERLAPPING_CHECK_COUNT)]
                outcomes = [future.result(timeout=scaled_test_hang_guard_seconds()) for future in pending]
            assert send.call_count == LISTING_OVERLAPPING_CHECK_COUNT, send.call_args_list
            assert all(call.args[0] == f"{vendor}:{listed}" for call in send.call_args_list), send.call_args_list
            for estimate, result, unavailable in outcomes:
                assert unavailable is None, unavailable
                assert estimate["used_model"] == result["used_model"] == f"{vendor}:{listed}"
                assert estimate["requested_model"] == result["requested_model"] == f"{vendor}:{LISTING_OLD_MODEL}"
                assert LISTING_OLD_MODEL in estimate["note"] and listed in estimate["note"]
                evidence = reliability._acceptance_call_evidence(result)
                outcome = reliability._acceptance_reply_outcome(row, result, None, "answered", evidence)
                assert LISTING_OLD_MODEL in outcome["detail"] and listed in outcome["detail"]
            assert LISTING_OLD_MODEL in catalog.lane_unserved_ids(lane)
    finally:
        lane_servability.audit_merge_lane_marks(lane, [], [])
        catalog._CACHE_MEM["mtime"] = None


def test_release_listing_survives_expired_mark_for_every_plan():
    for vendor, lane, listed in (("gemini", "gemini", LISTING_NEW_MODEL + "-medium"),
                                 (LISTING_GENERIC_VENDOR, LISTING_GENERIC_LANE, LISTING_NEW_MODEL)):
        row = {"id": "listing-proof", "route": lane, "route_kind": "plan_lane", "promise": "route-answers"}
        promise = SimpleNamespace(estimate={"calls": 1, "input_tokens": 1, "output_tokens": 1, "seconds": 1})
        with (patch.object(reference_data, "lane_spec", return_value={"provider": vendor}),
              patch.object(reference_data, "route_lane_base", return_value=LISTING_OLD_MODEL),
              patch.object(reference_data, "model_record", return_value={"successor": {"id": LISTING_NEW_MODEL}}),
              patch.object(references, "resolve_lane_unserved_ids", return_value=[]),
              patch.object(references, "resolve_lane_listing_model_ids", return_value=[listed]),
              patch.object(references, "resolve_lane_model_ids", return_value=[]),
              patch.object(references, "resolve_lane_model_for_tier", return_value=None),
              patch.object(reliability.config, "shed_lanes", return_value=set()),
              patch.object(reference_data, "realtime_cost", return_value=0),
              patch.object(reliability._execution_accessors, "resolve_call",
                           return_value={"text": "ok", "executor": lane}) as send):
            # Ordinary calls consume this exact fact and resolve the same catalog successor.
            reason = vendor_call.known_unserved_reason(vendor, LISTING_OLD_MODEL, target_lane=lane)
            ordinary, notice = vendor_call.resolve_unserved_model(
                vendor, LISTING_OLD_MODEL, reason=reason, target_lane=lane)
            selected, explanation = vendor_call.acceptance_lane_served_model(vendor, LISTING_OLD_MODEL, lane)
            assert selected == ordinary == listed, (vendor, selected, ordinary)
            assert reason == notice["reason"] == "not_served_on_lane"
            assert LISTING_OLD_MODEL in explanation and listed in explanation and "not_served_on_lane" in explanation
            estimate = distribution.estimate_acceptance_row(row, promise)
            assert estimate["runnable"] and estimate["used_model"] == f"{vendor}:{listed}"
            result, unavailable = reliability._call_acceptance_route(
                {**row, "arguments": {"timeout_s": LISTING_TIMEOUT_SECONDS}}, "question")
            assert unavailable is None and send.call_args.args[0] == estimate["used_model"]
            evidence = reliability._acceptance_call_evidence(result)
            assert evidence["requested_model"] == estimate["requested_model"]
            assert evidence["used_model"] == estimate["used_model"]
            assert evidence["model_replacement_reason"] == explanation
            for problem in (None, "reply failed"):
                outcome = reliability._acceptance_reply_outcome(row, result, problem, "answered", evidence)
                assert explanation in outcome["detail"]


def test_listing_keeps_expired_marks_until_model_returns():
    expired = (datetime.now(timezone.utc) - timedelta(hours=LISTING_MARK_TTL_HOURS * 2)).isoformat()
    for lane, suffix in ((LISTING_GENERIC_LANE, ""), ("gemini", "-medium")):
        for listing, removed in (([LISTING_NEW_MODEL + suffix], []),
                                 ([LISTING_OLD_MODEL + suffix], [LISTING_OLD_MODEL]),
                                 (None, [LISTING_OLD_MODEL]), ([], [LISTING_OLD_MODEL])):
            marks = {LISTING_OLD_MODEL: expired}
            with (patch.object(references, "resolve_lane_listing_model_ids", return_value=listing),
                  patch.object(reference_data, "resolve_lane_unserved_mark_times", return_value=marks),
                  patch.object(model_route_report, "_strict_servability_mark_times", return_value=marks),
                  patch.object(reference_data, "route_lane_base", return_value=LISTING_OLD_MODEL),
                  patch.object(lane_servability, "_int_cfg", return_value=LISTING_MARK_TTL_HOURS),
                  patch.object(reference_data, "resolve_merge_lane_observation") as merge):
                assert lane_servability.expire_lane_unserved_marks(lane) == removed
                assert merge.called is bool(removed)
                reported = model_route_report._exact_route_active_mark(lane, LISTING_GENERIC_VENDOR, LISTING_OLD_MODEL)
                assert (reported or {}).get("verdict") == (None if removed else "rejected")


def test_model_refusal_names_successor_without_claiming_host_skipped_plan():
    with patch.object(reference_data, "model_record", return_value={"successor": {"id": LISTING_NEW_MODEL}}):
        try:
            execution_accessors.resolve_unlisted_gemini_tier(
                LISTING_OLD_MODEL, None, LISTING_OLD_MODEL + "-medium", [LISTING_NEW_MODEL + "-medium"], LISTING_NEW_MODEL)
        except LaneUnavailableRefusal as refusal:
            message = str(refusal)
        else:
            raise AssertionError("a caller that forbids a swap must still be refused")
    assert "select it explicitly" not in message
    assert LISTING_NEW_MODEL in message and LISTING_OLD_MODEL in message and "substitution" in message
    request = {"route": "gemini", "route_kind": "plan_lane", "arguments": {"timeout_s": LISTING_TIMEOUT_SECONDS}}
    with (patch.object(reference_data, "route_lane_base", return_value=LISTING_OLD_MODEL),
          patch.object(vendor_call, "acceptance_lane_served_model", return_value=(LISTING_OLD_MODEL, None)),
          patch.object(reliability._execution_accessors, "resolve_call", side_effect=LaneUnavailableRefusal(message))):
        result, unavailable = reliability._call_acceptance_route(request, "question")
    assert result is None and "this host does not use" not in str(unavailable)
    assert LISTING_OLD_MODEL in str(unavailable) and LISTING_NEW_MODEL in str(unavailable)


def test_long_prompt_marker_is_readable_unique_and_exact():
    request = {"route": LISTING_GENERIC_LANE, "route_kind": "plan_lane",
               "arguments": {"prompt_characters": END_MARKER_PROOF_CHARACTERS},
               "uses": {"refusal_reason": None, "prompt_fits_route_input": lambda *_: (True, None),
                        "not_consumed_whole": "not_consumed_whole"}}
    seen = []

    def copy_end_marker(prompt):
        marker = prompt.splitlines()[-1]
        words = marker.split()
        assert len(words) > 1 and all(word.isalpha() for word in words), marker
        assert marker not in prompt.removesuffix(marker)
        seen.append(marker)
        return {"text": marker, "executor": LISTING_GENERIC_LANE}

    with ExitStack() as stack:
        send = stack.enter_context(patch.object(reliability, "_call_acceptance_route"))
        for reply, expected in ((lambda marker: marker, "passed"),
                                (lambda marker: "  \n".join(marker.upper().split()), "passed"),
                                (lambda marker: " ".join(marker.split()[:-1]), "failed"),
                                (lambda marker: "wrong " + " ".join(marker.split()[1:]), "failed"),
                                (lambda marker: marker + "x", "failed"),
                                (lambda marker: "prefix " + marker, "failed")):
            def marker_reply(_request, prompt, reply=reply):
                result = copy_end_marker(prompt)
                result["text"] = reply(result["text"])
                return result, None
            send.side_effect = marker_reply
            assert reliability.check_long_prompt_arrives_whole(request)["state"] == expected
        def end_removed_reply(_request, prompt):
            marker = prompt.splitlines()[-1]
            carried = prompt.removesuffix(marker)
            assert marker not in carried
            return {"text": carried.splitlines()[-1], "executor": LISTING_GENERIC_LANE}, None
        send.side_effect = end_removed_reply
        assert reliability.check_long_prompt_arrives_whole(request)["state"] == "failed"
    assert len(seen) == len(set(seen))
    # The existing common number words form a declared alphabet; draws are independent.
    assert len(seen[0].split()) * math.log2(len(reliability.ACCEPTANCE_NUMBER_UNITS)) >= END_MARKER_REQUIRED_BITS


if __name__ == "__main__":
    regression_failures = []
    for regression in (test_release_check_sends_listed_successor_after_mark_ttl,
                       test_release_listing_survives_expired_mark_for_every_plan,
                       test_listing_keeps_expired_marks_until_model_returns,
                       test_model_refusal_names_successor_without_claiming_host_skipped_plan,
                       test_long_prompt_marker_is_readable_unique_and_exact):
        try:
            regression()
            print(f"PASS {regression.__name__}")
        except Exception:
            traceback.print_exc()
            regression_failures.append(regression.__name__)
    print(f"Failed regressions: {regression_failures}")
    sys.exit(bool(regression_failures))
