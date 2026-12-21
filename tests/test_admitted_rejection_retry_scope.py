"""A definitive rejection can be retried after admission; an unknown outcome cannot."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-admitted-rejection-retry-")

import time
from types import SimpleNamespace
from unittest.mock import patch

import openai
from spendguard import adapters, models
from spendguard.generate.execution import execution_accessors
from spendguard.manage.routing.lane_fan_coordination import FanAdmissionClock
from test_generation_knob_400_self_heal import (
    TEST_INTENT, TEST_MODEL, TEST_PROMPT, UNSUPPORTED_KNOB_VALUE,
    SimulatedBadRequestError, _successful_openai_reply,
)

ADMISSION_BOUND = 30.0


def test_admitted_validation_rejection_retries_but_timeout_does_not():
    for is_timeout in (False, True):
        sends = []
        def provider_create(_sends=sends, _is_timeout=is_timeout, **body):
            _sends.append(body)
            if _is_timeout:
                raise TimeoutError("response lost after send")
            if "temperature" in body:
                raise SimulatedBadRequestError("temperature", body["temperature"])
            return _successful_openai_reply()

        clock = FanAdmissionClock([0], admission_bound=ADMISSION_BOUND, execution_bound=ADMISSION_BOUND,
                                  monotonic=time.monotonic)
        token = execution_accessors.bulk_fan_admission_context.set(
            (clock.admission_deadline, lambda clock=clock: clock.record_fan_admission(0), clock.task_deadlines(0)))
        try:
            client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=provider_create)))
            with patch.object(models, "reasons_by_default", return_value=False), \
                 patch.object(adapters.config, "api_key", return_value=object()), \
                 patch.object(openai, "OpenAI", return_value=client):
                result = adapters.call(TEST_MODEL, TEST_PROMPT, temperature=UNSUPPORTED_KNOB_VALUE,
                                       max_tokens=adapters.TOKEN_FLOOR, intent=TEST_INTENT, measurement=True,
                                       metered_only=True, no_substitution=True, _route=False, _no_guard=True, retries=0)
            assert bool(result.get("error")) == is_timeout, result
            assert len(sends) == (1 if is_timeout else 2), sends
            if not is_timeout:
                assert "temperature" not in sends[1]
        finally:
            execution_accessors.bulk_fan_admission_context.reset(token)


if __name__ == "__main__":
    test_admitted_validation_rejection_retries_but_timeout_does_not()
    print("OK admitted rejection retry scope")
