"""Exercise executor evidence through the lane decision boundary."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-executor-evidence-")

from types import SimpleNamespace
from unittest.mock import patch

from spendguard.generate.execution import subscription_exec
from spendguard.manage.token_operations import lane_recovery
from test_lane_failure_decision_grid import observe_lane_failure_cell

RECOVERY_EVIDENCE_COUNT = 25
RECOVERY_EVIDENCE_BACKOFF_DEFAULT_SECONDS = 1.2
RECOVERY_EVIDENCE_BACKOFF_MULTIPLIER_DEFAULT = 2.0
RECOVERY_EVIDENCE_POLL_DEFAULT_SECONDS = 1.0
RECOVERY_EVIDENCE_JITTER_MAX_FACTOR = 2
RECOVERY_EVIDENCE_CALLER_DEADLINE_FACTOR = 2


def test_subscription_executor_retains_error_through_decision():
    error = "\n" + "executor detail " * 30 + "end of executor evidence\n"
    completed = SimpleNamespace(returncode=1, stderr=error, stdout="")
    with (patch.object(subscription_exec, "_bin", return_value="fixture-cli"),
          patch.object(subscription_exec, "run_owned_lane_subprocess", return_value=completed)):
        result = observe_lane_failure_cell(refuse_billed=True,
                                           executor_result=lambda: subscription_exec.run_prompt("fixture"))
    assert error in result["recorded_reason"], result


def test_queue_final_error_and_initial_error_reach_decision():
    initial, final = "initial lane failure", "final poll failure"
    result = observe_lane_failure_cell(refuse_billed=True, changing_errors=[initial, initial, final])
    assert initial in result["recorded_reason"] and final in result["recorded_reason"], result


def test_queue_intermediate_errors_reach_decision_in_order():
    errors = ["initial failure A", "poll failure B", "poll failure C"]
    result = observe_lane_failure_cell(refuse_billed=True, changing_errors=[errors[0], *errors])
    reason = result["recorded_reason"]
    assert all(error in reason for error in errors), result
    assert [reason.index(error) for error in errors] == sorted(reason.index(error) for error in errors), result
    assert f"final poll: {errors[-1]}" in reason, result


def test_queue_retains_all_distinct_errors():
    errors = [f"poll evidence {index:02}" for index in range(RECOVERY_EVIDENCE_COUNT)]
    base = max(RECOVERY_EVIDENCE_BACKOFF_DEFAULT_SECONDS,
               lane_recovery.recovery_setting("backoff_s", RECOVERY_EVIDENCE_BACKOFF_DEFAULT_SECONDS))
    multiplier = max(RECOVERY_EVIDENCE_BACKOFF_MULTIPLIER_DEFAULT,
                     lane_recovery.recovery_setting("backoff_multiplier", RECOVERY_EVIDENCE_BACKOFF_MULTIPLIER_DEFAULT))
    poll = lane_recovery.recovery_setting("queue_poll_s", RECOVERY_EVIDENCE_POLL_DEFAULT_SECONDS)
    max_delay = max(poll, RECOVERY_EVIDENCE_JITTER_MAX_FACTOR * base * multiplier ** RECOVERY_EVIDENCE_COUNT)
    deadline = (RECOVERY_EVIDENCE_COUNT + 1) * max_delay
    result = observe_lane_failure_cell(refuse_billed=True, changing_errors=[errors[0], *errors],
                                       queue_deadline=deadline,
                                       caller_timeout=deadline * RECOVERY_EVIDENCE_CALLER_DEADLINE_FACTOR)
    reason = result["recorded_reason"]
    assert all(error in reason for error in errors), result
    assert [reason.index(error + ";") for error in errors[:-1]] == sorted(
        reason.index(error + ";") for error in errors[:-1]), result


def test_repeated_final_queue_error_is_not_duplicated():
    initial, middle = "initial A", "poll B"
    result = observe_lane_failure_cell(refuse_billed=True, changing_errors=[initial, initial, middle, initial])
    reason = result["recorded_reason"]
    assert reason.count(initial) == 1 and reason.count(middle) == 1, result


def test_queue_keeps_equal_messages_from_distinct_error_types():
    class RecoveryEvidenceText(str):
        pass

    message = "same recovery evidence"
    result = observe_lane_failure_cell(refuse_billed=True,
                                       changing_errors=[message, message, RecoveryEvidenceText(message)])
    assert result["recorded_reason"].count(message) == 2, result


def test_failed_alternate_errors_survive_recovery_polls():
    errors = ["primary initial", "primary retry", "alternate attempt", "alternate retry",
              "primary poll", "alternate poll attempt", "alternate poll retry"]
    result = observe_lane_failure_cell(caller_intent=True, ready_alternate=True,
                                       no_metered_fallback=True, changing_errors=errors)
    reason = result["recorded_reason"]
    expected = [errors[1], errors[3], errors[4], errors[6]]
    assert all(error in reason for error in expected), result
    assert [reason.index(error) for error in expected] == sorted(reason.index(error) for error in expected), result


def test_alternate_typed_causes_reach_final_refusal():
    from test_lane_failure_decision_grid import LANE_GRID_LANE, LANE_GRID_ALTERNATE_LANE

    primary = {"kind": "unreviewed", "source": "primary", "reason": "primary auth unavailable"}
    alternate = {"kind": "failure", "source": "alternate", "reason": "alternate auth failed"}
    result = observe_lane_failure_cell(caller_intent=True, ready_alternate=True,
                                       no_metered_fallback=True, substitute_failure=True,
                                       auth_causes_by_lane={LANE_GRID_LANE: [primary],
                                                            LANE_GRID_ALTERNATE_LANE: [alternate]})
    assert primary in result["causes"] and alternate in result["causes"], result
    assert result["causes"].index(primary) < result["causes"].index(alternate), result


if __name__ == "__main__":
    import traceback
    failures = []
    for case in (test_subscription_executor_retains_error_through_decision,
                 test_queue_final_error_and_initial_error_reach_decision,
                 test_queue_intermediate_errors_reach_decision_in_order,
                 test_queue_retains_all_distinct_errors,
                 test_repeated_final_queue_error_is_not_duplicated,
                 test_queue_keeps_equal_messages_from_distinct_error_types,
                 test_failed_alternate_errors_survive_recovery_polls,
                 test_alternate_typed_causes_reach_final_refusal):
        try:
            case()
        except AssertionError:
            failures.append(traceback.format_exc())
    assert not failures, "\n".join(failures)
