"""The subprocess reason is carried by exception identity, never provider prose."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-refusal-contract-")

from spendguard.manage.admission.gate import PlanQuotaExhaustedRefusal, PlanQuotaRefusal
from spendguard.manage.admission.spend_refusal_error import (
    GateBlocked, LaneUnavailableRefusal, MeteredCallRefused,
)
from spendguard.manage.admission.gate import (
    BILLED_CALL_REFUSED, UNCLASSIFIED, RESILIENCE_REFUSED, GATE_NOT_SATISFIED, LANE_REFUSAL_EXIT_CODES,
    LANE_UNAVAILABLE, QUOTA_ADMISSION_REFUSED, QUOTA_EXHAUSTED, lane_failed_result_record, lane_refusal_record,
)


def test_lane_refusal_source_types():
    examples = ((GateBlocked, GATE_NOT_SATISFIED), (PlanQuotaExhaustedRefusal, QUOTA_EXHAUSTED),
                (PlanQuotaRefusal, QUOTA_ADMISSION_REFUSED),
                (LaneUnavailableRefusal, LANE_UNAVAILABLE), (MeteredCallRefused, BILLED_CALL_REFUSED),
                (RuntimeError, UNCLASSIFIED))
    for error_type, expected in examples:
        record, code = lane_refusal_record(error_type("quota exhausted lane unavailable"), intent="intent",
                                           count=30, threshold=25, signature="sig", lane="lane")
        assert record["reason_class"] == expected
        assert record["intent"] == "intent" and record["lane"] == "lane"
        assert code == LANE_REFUSAL_EXIT_CODES[expected]
    from spendguard.generate.work_integrity.bulk_resilience import BulkResilienceRefused
    err = BulkResilienceRefused("state", n_units=1, threshold=1, chunked=False, checkpointed=False, where="lane")
    record, _ = lane_refusal_record(err, intent="intent", count=1, threshold=1, signature=None)
    assert record["reason_class"] == RESILIENCE_REFUSED
    assert len(set(LANE_REFUSAL_EXIT_CODES.values())) == len(LANE_REFUSAL_EXIT_CODES)
    for source_class, expected in ((LANE_UNAVAILABLE, LANE_UNAVAILABLE), (None, UNCLASSIFIED),
                                   ("unrecognized", UNCLASSIFIED)):
        row = {"refusal_class": source_class, "error": "quota exhausted", "lane": "lane"}
        record, code = lane_failed_result_record(row, intent="intent", count=30, threshold=25, signature="sig")
        assert record["reason_class"] == expected and record["lane"] == "lane"
        assert code == LANE_REFUSAL_EXIT_CODES[expected]


def test_lane_fan_preserves_refusal_subtype():
    from unittest.mock import patch
    from spendguard import adapters, dispatch, lane_balance

    def refuse_lane(*args, **kwargs):
        raise LaneUnavailableRefusal("provider detail")

    with (patch.object(lane_balance, "_bulk_arms", return_value=[("codex", "model")]),
          patch.object(adapters, "call", side_effect=refuse_lane),
          patch.object(dispatch, "acquire_or_none", return_value=0),
          patch.object(dispatch, "release")):
        rows = lane_balance.bulk_delegate(["task"], "intent", refuse_billed=True)
    assert rows[0]["refusal_class"] == LANE_UNAVAILABLE


if __name__ == "__main__":
    test_lane_refusal_source_types()
    test_lane_fan_preserves_refusal_subtype()
    print("lane refusal contract: PASS")


def test_quota_preflight_distinguishes_exhaustion():
    from unittest.mock import patch
    from spendguard.analyze.treasury import lane_quota_cost

    row = {"lane": "lane", "calls": 1, "pct_of_cap": 10, "quota_known": True,
           "basis": "measured", "live_remaining_pct": 1, "cost_evidence_degraded": False,
           "est_tokens": 1, "effective_token_usd": None, "samples": 5}
    with patch.object(lane_quota_cost, "estimate_lane_quota", return_value=[row]):
        try:
            lane_quota_cost.quota_preflight({"lane": 1})
        except PlanQuotaExhaustedRefusal:
            pass
        else:
            raise AssertionError("known quota shortfall did not raise PlanQuotaExhaustedRefusal")


test_quota_preflight_distinguishes_exhaustion()
