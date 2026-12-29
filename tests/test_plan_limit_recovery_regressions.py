"""Keep retry evidence, derived defaults, and branch imports aligned with plan recovery."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-plan-limit-recovery-regressions-")

import ast
import inspect
import textwrap

from spendguard.generate.execution import adapters
from spendguard.manage.token_operations import dispatch, lane_recovery
from spendguard.store.configuration import config

from lane_failure_categorical_model import lane_failure_configured_defaults


PLAN_RETRY_FIXTURE_LANE = "fixture-plan"
PLAN_RETRY_FIXTURE_DELAY_S = 0.001
PLAN_RETRY_FIXTURE_REFUSAL = {
    "error": "fixture refusal", "status_code": lane_recovery.LANE_RATE_LIMIT_STATUS,
    "retry_after_s": PLAN_RETRY_FIXTURE_DELAY_S,
}
PLAN_RETRY_FIXTURE_SUCCESS = {"text": "fixture reply"}
PLAN_RETRY_WAIT_RUNG = "rate_limit_wait"
PLAN_RETRY_WAIT_REASON = "rate_limited"
PLAN_RETRY_WAIT_ADMISSION = "suspended_then_reacquired"
PLAN_RECOVERY_MULTIPLIER_SETTING = "backoff_multiplier"


def test_transient_plan_retry_records_wait():
    responses = iter((dict(PLAN_RETRY_FIXTURE_REFUSAL), dict(PLAN_RETRY_FIXTURE_SUCCESS)))
    waits = []
    proof = lane_recovery.LaneRecoveryProof(PLAN_RETRY_FIXTURE_LANE)

    def retry_after_refusal(result, delay, deadline):
        waits.append((result, delay, deadline))

    result = lane_recovery.retry_free_lane(
        lambda: next(responses), proof,
        retry_rejection=retry_after_refusal,
        invoke_rejected_retry=lambda previous: next(responses),
    )
    assert result["text"] == PLAN_RETRY_FIXTURE_SUCCESS["text"]
    assert proof.attempts == len(waits) + 1
    assert waits[0][1] == PLAN_RETRY_FIXTURE_DELAY_S
    recorded_waits = [event for event in proof.events if event["rung"] == PLAN_RETRY_WAIT_RUNG]
    assert len(recorded_waits) == len(waits)
    assert recorded_waits[0]["reason"] == PLAN_RETRY_WAIT_REASON
    assert recorded_waits[0]["requested_s"] == PLAN_RETRY_FIXTURE_DELAY_S
    assert recorded_waits[0]["waited_s"] >= 0
    assert recorded_waits[0]["admission"] == PLAN_RETRY_WAIT_ADMISSION


def test_recovery_defaults_follow_retry_delay_owner():
    defaults = lane_failure_configured_defaults()
    assert callable(getattr(lane_recovery, "_lane_retry_delay_for_result", None))
    assert defaults[PLAN_RECOVERY_MULTIPLIER_SETTING] == lane_recovery.recovery_setting(
        PLAN_RECOVERY_MULTIPLIER_SETTING, defaults[PLAN_RECOVERY_MULTIPLIER_SETTING])


def test_new_guarded_imports_use_current_module():
    def imported_from(owner, module, symbol):
        tree = ast.parse(textwrap.dedent(inspect.getsource(owner)))
        return any(
            isinstance(node, ast.ImportFrom) and node.module == module and
            any(alias.name == symbol for alias in node.names)
            for node in ast.walk(tree)
        )

    token_module = dispatch.__name__.rsplit(".", 1)[0]
    configuration_module = config.__name__.rsplit(".", 1)[0]
    assert imported_from(adapters._call_guarded, token_module, "dispatch")
    assert imported_from(adapters._call_guarded, token_module, "lane_recovery")
    assert imported_from(dispatch.record_shared_concurrency_outcome, configuration_module, "config")
    assert imported_from(dispatch.hold_plan_until_reset, configuration_module, "config")


if __name__ == "__main__":
    failures = []
    for test in (test_transient_plan_retry_records_wait,
                 test_recovery_defaults_follow_retry_delay_owner,
                 test_new_guarded_imports_use_current_module):
        try:
            test()
        except (AssertionError, AttributeError, ValueError) as error:
            failures.append(f"{test.__name__}: {type(error).__name__}: {error}")
    assert not failures, "\n".join(failures)
