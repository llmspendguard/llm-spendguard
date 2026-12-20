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


if __name__ == "__main__":
    import traceback
    failures = []
    for case in (test_subscription_executor_retains_error_through_decision,
                 test_queue_final_error_and_initial_error_reach_decision):
        try:
            case()
        except AssertionError:
            failures.append(traceback.format_exc())
    assert not failures, "\n".join(failures)
