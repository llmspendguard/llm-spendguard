"""Offline proof that a caller's deliberate stream stop settles its observed work."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-client-closed-stream-")

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch


STREAM_MODEL = "gpt-5-nano"
STREAM_INTENT = "client-closed-stream-proof"
STREAM_INPUT_TOKENS = 10
STREAM_REQUESTED_OUTPUT_TOKENS = 1000
STREAM_EVENT_COUNT = 200
STREAM_DELTA_TEXT = "word "
STREAM_NEXT_OUTPUT_TOKENS = 1
STREAM_REPORTED_OUTPUT_TOKENS = 2


class SettlementProofStream:
    def __init__(self, events):
        self.events = iter(events)

    def __iter__(self):
        return self.events

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def close(self):
        return None


def test_preflight_shaped_stop_settles_and_admits_next_call():
    from spendguard.store.call_corpus import calls
    from spendguard.store.configuration import config
    from spendguard.manage.admission import gate
    from spendguard.store.reference_data import pricing
    from spendguard.store.spend_search.ledger_read_contracts import unfinished_exposure_of

    event = SimpleNamespace(type="message_start",
                            message=SimpleNamespace(usage=SimpleNamespace(input_tokens=STREAM_INPUT_TOKENS)))
    with calls.context(intent=STREAM_INTENT):
        with gate._observe_stream(SettlementProofStream((event, event)), STREAM_MODEL,
                                  {"stream": True, "max_output_tokens": STREAM_REQUESTED_OUTPUT_TOKENS},
                                  lambda _kw: (STREAM_MODEL, STREAM_INPUT_TOKENS, STREAM_REQUESTED_OUTPUT_TOKENS),
                                  time.monotonic(), False) as stream:
            next(iter(stream))
    spent = calls.intent_spend(STREAM_INTENT)
    assert unfinished_exposure_of(spent).count == 0
    row = calls._calls_db().execute(
        "SELECT out_tok,settlement_complete,cost,finish FROM calls WHERE model=? ORDER BY id DESC LIMIT 1",
        (STREAM_MODEL,),
    ).fetchone()
    assert row[0] == 0 and row[1] == 1 and row[2] is not None and row[3] == "client_closed"
    next_estimate = pricing.realtime_cost(STREAM_MODEL, STREAM_INPUT_TOKENS, STREAM_NEXT_OUTPUT_TOKENS)
    cap = row[2] + next_estimate
    with patch.object(config, "intent_cap", return_value=cap), patch.object(config, "matching_intent_family_caps", return_value={}), \
            patch.object(gate, "_allow", return_value=False):
        gate._intent_door_gate(STREAM_INTENT, next_estimate, "openai", STREAM_MODEL)


def test_many_deltas_are_counted_without_retaining_text():
    from spendguard.generate.spend_capture import realtime_spend_recorder as capture
    calls_recorded = []
    events = (SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=STREAM_DELTA_TEXT))])
              for _ in range(STREAM_EVENT_COUNT))
    proxy = capture._observe_stream(events, STREAM_MODEL, {"stream": True},
                                    lambda _kw: (STREAM_MODEL, STREAM_INPUT_TOKENS, STREAM_REQUESTED_OUTPUT_TOKENS),
                                    time.monotonic(), False,
                                    record_rt=lambda *args, **kwargs: calls_recorded.append((args, kwargs)))
    reader = iter(proxy)
    for _ in range(STREAM_EVENT_COUNT):
        next(reader)
    reader.close()
    assert len(calls_recorded) == 1
    args, kwargs = calls_recorded[0]
    assert args[3] >= STREAM_EVENT_COUNT
    assert kwargs["partial_usage"] is False
    assert kwargs["basis"] == capture.budget_basis_estimate()
    assert "client_closed" == kwargs["finish"]
    assert "received_text" not in object.__getattribute__(proxy, "_sg")[1]


def test_async_client_close_and_transport_failure_remain_distinct():
    from spendguard.generate.spend_capture import realtime_spend_recorder as capture

    async def exercise(transport_error):
        recorded = []

        async def source():
            yield SimpleNamespace(type="response.output_text.delta", delta=STREAM_DELTA_TEXT)
            if transport_error:
                raise ConnectionError("transport failed")
            yield SimpleNamespace(type="response.output_text.delta", delta=STREAM_DELTA_TEXT)

        proxy = capture._observe_stream(source(), STREAM_MODEL, {"stream": True},
                                        lambda _kw: (STREAM_MODEL, STREAM_INPUT_TOKENS, STREAM_REQUESTED_OUTPUT_TOKENS),
                                        time.monotonic(), True,
                                        record_rt=lambda *args, recorded=recorded, **kwargs: recorded.append((args, kwargs)))
        reader = proxy.__aiter__()
        await reader.__anext__()
        if transport_error:
            try:
                await reader.__anext__()
            except ConnectionError:
                pass
            else:
                raise AssertionError("transport error was hidden")
        else:
            await reader.aclose()
        return recorded

    stopped = asyncio.run(exercise(False))
    broken = asyncio.run(exercise(True))
    assert stopped[0][1]["partial_usage"] is False and stopped[0][0][3] >= 1
    assert broken[0][1]["partial_usage"] is True and broken[0][0][3] is None


def test_received_chat_responses_and_anthropic_fragments_are_counted():
    from spendguard.generate.spend_capture import realtime_spend_recorder as capture

    chat_delta = SimpleNamespace(content=STREAM_DELTA_TEXT, reasoning_content=STREAM_DELTA_TEXT,
                                 tool_calls=[SimpleNamespace(function=SimpleNamespace(arguments=STREAM_DELTA_TEXT))])
    chat = SimpleNamespace(choices=[SimpleNamespace(delta=chat_delta)])
    responses = [SimpleNamespace(type=event_type, delta=STREAM_DELTA_TEXT) for event_type in (
        "response.output_text.delta", "response.function_call_arguments.delta",
        "response.reasoning_summary_text.delta")]
    anthropic = SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(
        text=STREAM_DELTA_TEXT, partial_json=STREAM_DELTA_TEXT, thinking=STREAM_DELTA_TEXT))
    for events in ((chat,), tuple(responses), (anthropic,)):
        recorded = []
        running_usage = SimpleNamespace(usage=SimpleNamespace(input_tokens=STREAM_INPUT_TOKENS,
                                                               output_tokens=STREAM_REPORTED_OUTPUT_TOKENS))
        proxy = capture._observe_stream(iter((running_usage, *events, chat)), STREAM_MODEL, {"stream": True},
                                        lambda _kw: (STREAM_MODEL, STREAM_INPUT_TOKENS, STREAM_REQUESTED_OUTPUT_TOKENS),
                                        time.monotonic(), False,
                                        record_rt=lambda *args, recorded=recorded, **kwargs: recorded.append((args, kwargs)))
        reader = iter(proxy)
        next(reader)
        for _ in events:
            next(reader)
        reader.close()
        assert len(recorded) == 1
        assert recorded[0][0][3] > STREAM_REPORTED_OUTPUT_TOKENS
        assert recorded[0][1]["basis"] == capture.budget_basis_estimate()


def test_break_caller_exception_and_transport_exit_have_distinct_finality():
    from spendguard.generate.spend_capture import realtime_spend_recorder as capture

    class TransportExitStream(SettlementProofStream):
        def __exit__(self, *_exc):
            raise ConnectionError("transport failed on exit")

    def observed(inner, action):
        recorded = []
        proxy = capture._observe_stream(inner, STREAM_MODEL, {"stream": True},
                                        lambda _kw: (STREAM_MODEL, STREAM_INPUT_TOKENS, STREAM_REQUESTED_OUTPUT_TOKENS),
                                        time.monotonic(), False,
                                        record_rt=lambda *args, **kwargs: recorded.append((args, kwargs)))
        if action == "break":
            for _event in proxy:
                break
        elif action == "caller_error":
            try:
                with proxy as reader:
                    next(iter(reader))
                    raise ValueError("caller stopped")
            except ValueError:
                pass
        else:
            try:
                with proxy as reader:
                    next(iter(reader))
            except ConnectionError:
                pass
        assert len(recorded) == 1
        return recorded[0]

    events = (SimpleNamespace(type="response.output_text.delta", delta=STREAM_DELTA_TEXT),) * 2
    for action in ("break", "caller_error"):
        args, kwargs = observed(SettlementProofStream(events), action)
        assert args[3] >= 1 and kwargs["partial_usage"] is False
        assert kwargs["finish"] == "client_closed"
    args, kwargs = observed(TransportExitStream(events), "transport_exit")
    assert args[3] is None and kwargs["partial_usage"] is True, (args, kwargs)
    assert kwargs["finish"] == "transport_error"


def test_explicit_close_settles_and_close_transport_error_does_not():
    from spendguard.generate.spend_capture import realtime_spend_recorder as capture

    class ClosableStream(SettlementProofStream):
        def __init__(self, events, fail_close):
            super().__init__(events)
            self.fail_close = fail_close

        def close(self):
            if self.fail_close:
                raise ConnectionError("transport failed on close")

    for fail_close in (False, True):
        recorded = []
        events = (SimpleNamespace(type="response.output_text.delta", delta=STREAM_DELTA_TEXT),)
        proxy = capture._observe_stream(ClosableStream(events, fail_close), STREAM_MODEL, {"stream": True},
                                        lambda _kw: (STREAM_MODEL, STREAM_INPUT_TOKENS, STREAM_REQUESTED_OUTPUT_TOKENS),
                                        time.monotonic(), False,
                                        record_rt=lambda *args, recorded=recorded, **kwargs: recorded.append((args, kwargs)))
        reader = iter(proxy)
        next(reader)
        try:
            proxy.close()
        except ConnectionError:
            assert fail_close
        else:
            assert not fail_close
        assert len(recorded) == 1
        args, kwargs = recorded[0]
        assert kwargs["partial_usage"] is fail_close
        assert kwargs["finish"] == ("transport_error" if fail_close else "client_closed")
        assert (args[3] is None) is fail_close
        reader.close()


def test_client_close_without_usage_or_content_uses_request_fallback():
    from spendguard.generate.spend_capture import realtime_spend_recorder as capture

    recorded = []
    proxy = capture._observe_stream(SettlementProofStream(()), STREAM_MODEL,
                                    {"stream": True, "max_output_tokens": STREAM_REQUESTED_OUTPUT_TOKENS},
                                    lambda _kw: (STREAM_MODEL, STREAM_INPUT_TOKENS, STREAM_REQUESTED_OUTPUT_TOKENS),
                                    time.monotonic(), False,
                                    record_rt=lambda *args, **kwargs: recorded.append((args, kwargs)))
    proxy.close()
    assert len(recorded) == 1
    args, kwargs = recorded[0]
    assert args[3] == STREAM_REQUESTED_OUTPUT_TOKENS
    assert kwargs["partial_usage"] is False
    assert kwargs["basis"] == capture.budget_basis_estimate()
    assert kwargs["finish"] == "client_closed"


def test_last_vendor_usage_is_floor_for_client_stop_estimate():
    from spendguard.generate.spend_capture import realtime_spend_recorder as capture

    recorded = []
    usage_event = SimpleNamespace(usage=SimpleNamespace(input_tokens=STREAM_INPUT_TOKENS,
                                                        output_tokens=STREAM_EVENT_COUNT))
    delta_event = SimpleNamespace(type="response.output_text.delta", delta=STREAM_DELTA_TEXT)
    proxy = capture._observe_stream(SettlementProofStream((usage_event, delta_event)), STREAM_MODEL,
                                    {"stream": True},
                                    lambda _kw: (STREAM_MODEL, STREAM_INPUT_TOKENS, STREAM_REQUESTED_OUTPUT_TOKENS),
                                    time.monotonic(), False,
                                    record_rt=lambda *args, **kwargs: recorded.append((args, kwargs)))
    reader = iter(proxy)
    next(reader)
    next(reader)
    reader.close()
    assert recorded[0][0][3] == STREAM_EVENT_COUNT
    assert recorded[0][1]["basis"] == capture.budget_basis_estimate()


if __name__ == "__main__":
    test_preflight_shaped_stop_settles_and_admits_next_call()
    test_many_deltas_are_counted_without_retaining_text()
    test_async_client_close_and_transport_failure_remain_distinct()
    test_received_chat_responses_and_anthropic_fragments_are_counted()
    test_break_caller_exception_and_transport_exit_have_distinct_finality()
    test_explicit_close_settles_and_close_transport_error_does_not()
    test_client_close_without_usage_or_content_uses_request_fallback()
    test_last_vendor_usage_is_floor_for_client_stop_estimate()
