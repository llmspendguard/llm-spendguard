"""Exercise scoped admission through the real SDK client with an offline transport."""
import json
import uuid
from unittest.mock import patch

import httpx
import openai

from spendguard.manage.admission import gate
from spendguard.generate.execution import providers
from spendguard.manage.admission.billed_ceiling_scope import BilledCeilingRefused, _unverified_billed_request_ceiling
from spendguard.store.reference_data import pricing
from spendguard.store.reference_data.request_billed_bound import strict_request_billed_bound

_MODEL = uuid.uuid4().hex
_API_KEY = uuid.uuid4().hex
_CAP = 64
_RETRIES = 3
_RATES = {"provider": "openai", "in_": 1, "out": 2, "cached_in": 1}
_REQUEST = {"model": _MODEL, "messages": [{"role": "user", "content": "hello"}],
            "max_completion_tokens": _CAP}


def sdk_door_reservation_test():
    hits = []

    def respond(request):
        hits.append(request)
        return httpx.Response(200, json={"id": "fixture", "object": "chat.completion", "created": 0,
                                         "model": _MODEL, "choices": [],
                                         "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                                   "total_tokens": 2}})

    transport = httpx.MockTransport(respond)
    client = openai.OpenAI(api_key=_API_KEY, max_retries=0, http_client=httpx.Client(transport=transport))
    with patch.object(pricing, "price", return_value=_RATES), patch.object(pricing, "realtime_cost", return_value=0.0), \
            patch.object(gate, "_disabled", return_value=True):
        bound = strict_request_billed_bound(_MODEL, "openai", _REQUEST)
        with _unverified_billed_request_ceiling(bound) as scope:
            client.chat.completions.create(**_REQUEST)
            assert len(hits) == 1
            assert scope.billed_ceiling_snapshot()["admitted"] == 1
        with _unverified_billed_request_ceiling(0) as scope:
            try:
                client.chat.completions.create(**_REQUEST)
            except BilledCeilingRefused:
                pass
            else:
                raise AssertionError("request was sent beyond the ceiling")
            assert len(hits) == 1
            assert scope.billed_ceiling_snapshot()["refused"] == 1
        client.max_retries = 1
        with _unverified_billed_request_ceiling(bound):
            try:
                client.chat.completions.create(**_REQUEST)
            except Exception as exc:
                assert getattr(exc, "reason", None) == "sdk_retries_enabled"
            else:
                raise AssertionError("SDK retries must fail closed")
            assert len(hits) == 1
    assert json.loads(hits[0].content)["model"] == _MODEL
    client.close()


def sdk_door_unknown_charge_test():
    hits = []

    def time_out(request):
        hits.append(request)
        raise httpx.ReadTimeout("provider response was not received", request=request)

    transport = httpx.MockTransport(time_out)
    client = openai.OpenAI(api_key=_API_KEY, max_retries=0, http_client=httpx.Client(transport=transport))
    with patch.object(pricing, "price", return_value=_RATES), patch.object(gate, "_disabled", return_value=True):
        bound = strict_request_billed_bound(_MODEL, "openai", _REQUEST)
        with _unverified_billed_request_ceiling(bound) as scope:
            try:
                client.chat.completions.create(**_REQUEST)
            except openai.APITimeoutError:
                pass
            else:
                raise AssertionError("transport timeout must propagate")
            state = scope.billed_ceiling_snapshot()
            assert len(hits) == 1
            assert state["settled"] == bound
            assert state["requests"][0]["outcome"] == "unknown_charge"
            try:
                client.chat.completions.create(**_REQUEST)
            except BilledCeilingRefused:
                pass
            else:
                raise AssertionError("unknown charge must consume the remaining headroom")
            assert len(hits) == 1
    client.close()


def sdk_door_retry_configuration_test():
    with patch.dict("os.environ", {"SPENDGUARD_SDK_MAX_RETRIES": str(_RETRIES)}), \
            patch.object(providers.config, "api_key", return_value=_API_KEY):
        outside = providers._oai_compat_client("openai")
        assert outside.max_retries == _RETRIES
        with _unverified_billed_request_ceiling(_CAP):
            inside = providers._oai_compat_client("openai")
            assert inside.max_retries == 0
            inside.close()
        outside.close()


if __name__ == "__main__":
    sdk_door_reservation_test()
    sdk_door_unknown_charge_test()
    sdk_door_retry_configuration_test()
    print("PASS billed ceiling SDK door")
