"""Exercise executor evidence through the lane decision boundary."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-executor-evidence-")

from types import SimpleNamespace
from unittest.mock import patch

from spendguard.generate.execution import subscription_exec
from test_lane_failure_decision_grid import observe_lane_failure_cell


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


def test_queue_error_limit_reports_omissions_and_final_error():
    from spendguard.generate.execution import adapters

    errors = ["initial A", "poll B", "poll C", "final D"]
    with patch.object(adapters, "_LANE_RECOVERY_ERROR_LIMIT", 2, create=True):
        result = observe_lane_failure_cell(refuse_billed=True, changing_errors=[errors[0], *errors])
    reason = result["recorded_reason"]
    assert all(error in reason for error in (errors[0], errors[1], errors[-1])), result
    assert "more omitted poll error observations" in reason, result


def test_repeated_final_queue_error_is_not_duplicated():
    initial, middle = "initial A", "poll B"
    result = observe_lane_failure_cell(refuse_billed=True, changing_errors=[initial, initial, middle, initial])
    reason = result["recorded_reason"]
    assert reason.count(initial) == 1 and reason.count(middle) == 1, result


def test_failed_alternate_errors_survive_recovery_polls():
    errors = ["primary initial", "primary retry", "alternate attempt", "alternate retry",
              "primary poll", "alternate poll attempt", "alternate poll retry"]
    result = observe_lane_failure_cell(caller_intent=True, ready_alternate=True,
                                       no_metered_fallback=True, changing_errors=errors)
    reason = result["recorded_reason"]
    expected = [errors[1], errors[3], errors[4], errors[6]]
    assert all(error in reason for error in expected), result
    assert [reason.index(error) for error in expected] == sorted(reason.index(error) for error in expected), result


def test_failed_alternate_errors_respect_recovery_limit():
    from spendguard.generate.execution import adapters

    errors = ["primary initial", "primary retry", "alternate attempt", "alternate retry", "primary poll"]
    with patch.object(adapters, "_LANE_RECOVERY_ERROR_LIMIT", 2):
        result = observe_lane_failure_cell(caller_intent=True, ready_alternate=True,
                                           no_metered_fallback=True, changing_errors=errors)
    reason = result["recorded_reason"]
    assert errors[3] in reason, result
    assert "more omitted poll error observations" in reason, result


if __name__ == "__main__":
    import traceback
    failures = []
    for case in (test_subscription_executor_retains_error_through_decision,
                 test_queue_final_error_and_initial_error_reach_decision,
                 test_queue_intermediate_errors_reach_decision_in_order,
                 test_queue_error_limit_reports_omissions_and_final_error,
                 test_repeated_final_queue_error_is_not_duplicated,
                 test_failed_alternate_errors_survive_recovery_polls,
                 test_failed_alternate_errors_respect_recovery_limit):
        try:
            case()
        except AssertionError:
            failures.append(traceback.format_exc())
    assert not failures, "\n".join(failures)
