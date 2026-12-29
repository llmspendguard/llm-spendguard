"""A retry budget must leave the permitted recovery ladder reachable."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-retry-successors-", enabled=__name__ == "__main__")

from test_lane_failure_decision_grid import (LANE_GRID_ANSWER, LANE_GRID_MODEL,
                                             LANE_GRID_TRANSIENT_STATUS, observe_lane_failure_cell)
from spendguard.manage.token_operations import lane_recovery
from unittest.mock import patch


EXPECTED_PAID_SENDS = 1
EXPECTED_NO_PAID_SENDS = 0
EXPECTED_QUEUE_ROWS = 1
EXPECTED_NO_QUEUE_ROWS = 0
LONG_PROVIDER_RETRY_DELAY_S = 140.0


def test_pinned_transient_uses_authorized_paid_route_once():
    outcome = observe_lane_failure_cell(choice="pinned", allow_metered_fallback=True,
                                        failure="http_transient", include_metered_dispatch_count=True)
    assert outcome["type"] == "CallResult", outcome
    assert outcome["metered_dispatch_count"] == EXPECTED_PAID_SENDS, outcome
    assert outcome["metered_models"] == [LANE_GRID_MODEL], outcome
    assert outcome["queue_rows"] == EXPECTED_QUEUE_ROWS, outcome
    assert outcome["recorded_reason"], outcome


def test_pinned_transient_without_permission_stays_free_and_records_refusal():
    outcome = observe_lane_failure_cell(choice="pinned", allow_metered_fallback=False,
                                        failure="http_transient", include_metered_dispatch_count=True)
    assert outcome["metered_dispatch_count"] == EXPECTED_NO_PAID_SENDS, outcome
    assert outcome["queue_rows"] == EXPECTED_QUEUE_ROWS, outcome
    assert outcome["recorded_reason"], outcome


def test_unpinned_transient_without_permission_reaches_durable_queue():
    outcome = observe_lane_failure_cell(failure="http_transient", allow_metered_fallback=False,
                                        include_metered_dispatch_count=True)
    assert outcome["metered_dispatch_count"] == EXPECTED_NO_PAID_SENDS, outcome
    assert outcome["queue_rows"] == EXPECTED_QUEUE_ROWS, outcome
    assert outcome["recorded_reason"], outcome


def test_explicit_no_paid_use_overrides_fallback_permission():
    outcome = observe_lane_failure_cell(choice="pinned", allow_metered_fallback=True,
                                        refuse_billed=True, failure="http_transient",
                                        include_metered_dispatch_count=True)
    assert outcome["metered_dispatch_count"] == EXPECTED_NO_PAID_SENDS, outcome
    assert outcome["queue_rows"] == EXPECTED_QUEUE_ROWS, outcome
    assert outcome["recorded_reason"], outcome


def test_transient_lane_recovery_during_wait_still_serves_plan():
    attempts = []

    def recover_after_refusal():
        attempts.append(len(attempts))
        if len(attempts) == EXPECTED_PAID_SENDS:
            return {"error": "transient fixture refusal", "status_code": LANE_GRID_TRANSIENT_STATUS}
        return {"text": LANE_GRID_ANSWER}

    outcome = observe_lane_failure_cell(choice="pinned", allow_metered_fallback=True,
                                        executor_result=recover_after_refusal,
                                        include_metered_dispatch_count=True)
    assert outcome["type"] == "CallResult", outcome
    assert outcome["metered_dispatch_count"] == EXPECTED_NO_PAID_SENDS, outcome
    assert outcome["queue_rows"] == EXPECTED_NO_QUEUE_ROWS, outcome
    assert len(attempts) > EXPECTED_PAID_SENDS, outcome


def test_long_provider_retry_delay_yields_to_permitted_successors():
    with patch.object(lane_recovery, "lane_retry_delay", lambda *args, **kwargs: LONG_PROVIDER_RETRY_DELAY_S):
        outcome = observe_lane_failure_cell(choice="pinned", allow_metered_fallback=True,
                                            failure="http_transient", include_metered_dispatch_count=True)
    assert outcome["type"] == "CallResult", outcome
    assert outcome["metered_dispatch_count"] == EXPECTED_PAID_SENDS, outcome
    assert outcome["queue_rows"] == EXPECTED_QUEUE_ROWS, outcome
    assert outcome["recorded_reason"], outcome


if __name__ == "__main__":
    test_pinned_transient_uses_authorized_paid_route_once()
    test_pinned_transient_without_permission_stays_free_and_records_refusal()
    test_unpinned_transient_without_permission_reaches_durable_queue()
    test_explicit_no_paid_use_overrides_fallback_permission()
    test_transient_lane_recovery_during_wait_still_serves_plan()
    test_long_provider_retry_delay_yields_to_permitted_successors()
