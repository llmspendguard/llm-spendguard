"""Exercise scoped admission through the real SDK client with an offline transport."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-billed-ceiling-sdk-door-")
import json
import uuid
from unittest.mock import patch

import httpx
import httpx2
import anthropic
import openai

from spendguard.manage.admission import gate
from spendguard.generate.execution import providers
from spendguard.manage.admission.billed_ceiling_scope import (BilledCeilingRefused, UnboundedBilledRequestRefused,
                                                            billed_request_ceiling)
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
        with billed_request_ceiling(bound) as scope:
            client.chat.completions.create(**_REQUEST)
            assert len(hits) == 1
            assert scope.billed_ceiling_snapshot()["admitted"] == 1
        with billed_request_ceiling(0) as scope:
            try:
                client.chat.completions.create(**_REQUEST)
            except BilledCeilingRefused:
                pass
            else:
                raise AssertionError("request was sent beyond the ceiling")
            assert len(hits) == 1
            assert scope.billed_ceiling_snapshot()["refused"] == 1
        client.max_retries = 1
        with billed_request_ceiling(bound):
            try:
                client.chat.completions.create(**_REQUEST)
            except Exception as exc:
                assert getattr(exc, "reason", None) == "sdk_retries_enabled"
            else:
                raise AssertionError("SDK retries must fail closed")
            assert len(hits) == 1
    assert json.loads(hits[0].content)["model"] == _MODEL
    client.close()


def sdk_door_uninstrumented_thread_test():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Thread

    hits = []
    def respond(request):
        hits.append(request)
        raise AssertionError("unreserved SDK request reached transport")

    client = openai.OpenAI(api_key=_API_KEY, max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(respond)))
    def attempt():
        try:
            client.chat.completions.create(**_REQUEST)
        except BilledCeilingRefused:
            return True
        return False

    try:
        with patch.object(pricing, "price", return_value=_RATES), patch.object(gate, "_disabled", return_value=True):
            with billed_request_ceiling(0) as scope:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    assert pool.submit(attempt).result()
                results = []
                thread = Thread(target=lambda: results.append(attempt()))
                thread.start()
                thread.join()
                assert results == [True]
                assert scope.billed_ceiling_snapshot()["refused"] == 2
                assert not hits
    finally:
        client.close()


def sdk_door_reported_usage_bound_violation_test():
    from spendguard.manage.admission.billed_ceiling_scope import BilledBoundViolation
    from spendguard.store.spend_search.ledger_read import LedgerReadRequest, read_ledger_rows
    from spendguard import config

    def respond(request):
        return httpx.Response(200, json={"id": "fixture", "object": "chat.completion", "created": 0,
                                        "model": _MODEL, "choices": [],
                                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    client = openai.OpenAI(api_key=_API_KEY, max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(respond)))
    try:
        with patch.object(pricing, "price", return_value=_RATES), patch.object(gate, "_disabled", return_value=False), \
                patch.object(gate, "_rt_precheck_guard"), patch.object(config, "budget_backend", return_value="sqlite"), \
                patch.object(gate, "_rt_account", wraps=gate._rt_account) as account:
            bound = strict_request_billed_bound(_MODEL, "openai", _REQUEST)
            with patch("spendguard.store.reference_data.realtime_cost", return_value=bound * 2), \
                    patch.object(pricing, "realtime_cost", return_value=bound * 2):
                try:
                    with billed_request_ceiling(bound) as scope:
                        result = client.chat.completions.create(**_REQUEST)
                        assert result.usage.total_tokens == 2
                        assert account.call_count == 1
                        rows = read_ledger_rows(LedgerReadRequest(columns=("model", "realtime_usd")))
                        assert any(row["model"] == _MODEL and float(row["realtime_usd"]) == bound * 2 for row in rows), (rows, bound)
                        state = scope.billed_ceiling_snapshot()
                        assert state["settled"] == bound * 2 and state["outstanding"] == 0
                        assert state["bound_violation_count"] == 1
                        try:
                            client.chat.completions.create(**_REQUEST)
                        except UnboundedBilledRequestRefused as exc:
                            assert exc.reason == "bound_violation"
                        else:
                            raise AssertionError("violated scope admitted another request")
                except BilledBoundViolation as exc:
                    assert exc.snapshot["bound_violation_count"] == 1
                else:
                    raise AssertionError("scope exit did not report bound violation")
    finally:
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
        with billed_request_ceiling(bound) as scope:
            try:
                client.chat.completions.create(**_REQUEST)
            except openai.APITimeoutError:
                pass
            else:
                raise AssertionError("transport timeout must propagate")
            state = scope.billed_ceiling_snapshot()
            assert len(hits) == 1
            assert state["settled"] == 0 and state["outstanding"] == bound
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
        with billed_request_ceiling(_CAP):
            inside = providers._oai_compat_client("openai")
            assert inside.max_retries == 0
            inside.close()
        outside.close()


def sdk_door_unbounded_request_reasons_test():
    hits = []

    def respond(request):
        hits.append(request)
        raise AssertionError("unbounded request reached the SDK transport")

    client = openai.OpenAI(api_key=_API_KEY, max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(respond)))
    no_cap = {key: value for key, value in _REQUEST.items() if key != "max_completion_tokens"}
    legacy_cap = {**no_cap, "max_tokens": _CAP}
    try:
        with patch.object(gate, "_disabled", return_value=True):
            for request, reason in ((no_cap, "missing_output_cap"),
                                    (legacy_cap, "reasoning_outside_cap")):
                with patch.object(pricing, "price", return_value=_RATES):
                    with billed_request_ceiling(_CAP) as scope:
                        try:
                            client.chat.completions.create(**request)
                        except UnboundedBilledRequestRefused as exc:
                            assert exc.reason == reason, (exc.reason, reason)
                        else:
                            raise AssertionError(f"unbounded request sent: {reason}")
                        assert not hits and scope.billed_ceiling_snapshot()["refused"] == 1
            with patch.object(pricing, "price", side_effect=pricing.PriceUnknownError("fixture")):
                estimated = strict_request_billed_bound(_MODEL, "openai", _REQUEST)
                with billed_request_ceiling(estimated) as scope:
                    try:
                        client.chat.completions.create(**_REQUEST)
                    except AssertionError as exc:
                        assert "reached the SDK transport" in str(exc)
                    else:
                        raise AssertionError("estimated request did not reach SDK transport")
                    assert len(hits) == 1 and scope.billed_ceiling_snapshot()["admitted"] == 1
    finally:
        client.close()


def sdk_door_status_settlement_test():
    from http import HTTPStatus

    for status, expected in ((HTTPStatus.BAD_REQUEST, "unknown_charge"),
                             (HTTPStatus.TOO_MANY_REQUESTS, "unknown_charge"),
                             (HTTPStatus.REQUEST_TIMEOUT, "unknown_charge"),
                             (HTTPStatus.CONFLICT, "unknown_charge"),
                             (HTTPStatus.INTERNAL_SERVER_ERROR, "unknown_charge")):
        def respond(request, status=status):
            return httpx.Response(status, json={"error": {"message": "fixture"}})

        transport = httpx.MockTransport(respond)
        client = openai.OpenAI(api_key=_API_KEY, max_retries=0, http_client=httpx.Client(transport=transport))
        with patch.object(pricing, "price", return_value=_RATES), patch.object(gate, "_disabled", return_value=True):
            bound = strict_request_billed_bound(_MODEL, "openai", _REQUEST)
            with billed_request_ceiling(bound) as scope:
                try:
                    client.chat.completions.create(**_REQUEST)
                except openai.APIStatusError:
                    pass
                else:
                    raise AssertionError("provider status must propagate")
                state = scope.billed_ceiling_snapshot()
                assert state["requests"][0]["outcome"] == expected, (status, state)
                assert state["settled"] == 0 and state["outstanding"] == bound
        client.close()


def anthropic_stream_rejection_settlement_test():
    from http import HTTPStatus

    def respond(request):
        return httpx2.Response(HTTPStatus.BAD_REQUEST, json={"type": "error", "error": {"type": "invalid_request_error",
                                                                                         "message": "fixture"}})

    transport = httpx2.MockTransport(respond)
    client = anthropic.Anthropic(api_key=_API_KEY, max_retries=0, http_client=httpx2.Client(transport=transport))
    request = {"model": _MODEL, "messages": [{"role": "user", "content": "hello"}], "max_tokens": _CAP}
    rates = {**_RATES, "provider": "anthropic"}
    with patch.object(pricing, "price", return_value=rates), patch.object(gate, "_disabled", return_value=True):
        bound = strict_request_billed_bound(_MODEL, "anthropic", request)
        with billed_request_ceiling(bound) as scope:
            try:
                with client.messages.stream(**request):
                    raise AssertionError("rejected stream cannot enter")
            except anthropic.BadRequestError:
                pass
            state = scope.billed_ceiling_snapshot()
            assert state["settled"] == 0, state
            assert state["requests"][0]["outcome"] == "unbilled_provider_error", state
    client.close()


def anthropic_status_and_timeout_settlement_test():
    from http import HTTPStatus

    for timeout in (False, True):
        def respond(request, timeout=timeout):
            if timeout:
                raise httpx2.ReadTimeout("fixture", request=request)
            return httpx2.Response(HTTPStatus.BAD_REQUEST, json={"type": "error", "error": {
                "type": "invalid_request_error", "message": "fixture"}})

        client = anthropic.Anthropic(api_key=_API_KEY, max_retries=0,
                                     http_client=httpx2.Client(transport=httpx2.MockTransport(respond)))
        request = {"model": _MODEL, "messages": [{"role": "user", "content": "hello"}], "max_tokens": _CAP}
        rates = {**_RATES, "provider": "anthropic"}
        try:
            with patch.object(pricing, "price", return_value=rates), patch.object(gate, "_disabled", return_value=True):
                bound = strict_request_billed_bound(_MODEL, "anthropic", request)
                with billed_request_ceiling(bound) as scope:
                    try:
                        client.messages.create(**request)
                    except (anthropic.APIStatusError, anthropic.APITimeoutError):
                        pass
                    else:
                        raise AssertionError("provider failure must propagate")
                    state = scope.billed_ceiling_snapshot()
                    assert state["settled"] == 0 and state["outstanding"] == (bound if timeout else 0), state
                    assert state["requests"][0]["outcome"] == (
                        "unknown_charge" if timeout else "unbilled_provider_error"), state
        finally:
            client.close()


def sdk_raw_response_control_header_test():
    hits = []

    def respond(request):
        hits.append(request)
        return httpx.Response(200, json={"id": "fixture", "object": "chat.completion", "created": 0,
                                        "model": _MODEL, "choices": [],
                                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    transport = httpx.MockTransport(respond)
    client = openai.OpenAI(api_key=_API_KEY, max_retries=0, http_client=httpx.Client(transport=transport))
    with patch.object(pricing, "price", return_value=_RATES), patch.object(pricing, "realtime_cost", return_value=0.0), \
            patch.object(gate, "_disabled", return_value=True):
        bound = strict_request_billed_bound(_MODEL, "openai", _REQUEST)
        with billed_request_ceiling(bound) as scope:
            client.chat.completions.with_raw_response.create(**_REQUEST)
            assert len(hits) == 1
            state = scope.billed_ceiling_snapshot()
            assert state["admitted"] == 1
            assert state["settled"] == 0
            assert state["requests"][0]["outcome"] == "reported_usage"
        with billed_request_ceiling(bound):
            try:
                client.chat.completions.create(**_REQUEST, extra_headers={"arbitrary": "header"})
            except UnboundedBilledRequestRefused as exc:
                assert exc.reason == "unsupported_content"
            else:
                raise AssertionError("arbitrary extra headers must be refused")
            assert len(hits) == 1
    client.close()


if __name__ == "__main__":
    sdk_door_reservation_test()
    sdk_door_uninstrumented_thread_test()
    sdk_door_reported_usage_bound_violation_test()
    sdk_door_unknown_charge_test()
    sdk_door_retry_configuration_test()
    sdk_door_unbounded_request_reasons_test()
    sdk_door_status_settlement_test()
    anthropic_stream_rejection_settlement_test()
    anthropic_status_and_timeout_settlement_test()
    sdk_raw_response_control_header_test()
    print("PASS billed ceiling SDK door")
