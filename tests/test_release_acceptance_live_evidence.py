"""Offline behavior proofs for the live release measurements and their private evidence."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-live-acceptance-")

from pathlib import Path
from contextlib import nullcontext
import asyncio
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import hashlib
import json
import re
import sys
import traceback


EVIDENCE_MARKER = "deadbeefcafebabe"
LIVE_EVIDENCE_ECHO_MARKER = 4321
LIVE_EVIDENCE_OTHER_MARKER = 5678
LIVE_EVIDENCE_INCORRECT_MARKER = LIVE_EVIDENCE_ECHO_MARKER + LIVE_EVIDENCE_OTHER_MARKER
DELIVERED_SECTION_COUNT = 800
DELIVERED_SECTION_DURATION = 435
SHORT_SECTION_DURATION = 104
MINIMUM_DURATION_SECONDS = 300
RECORDED_DURATION_SECONDS = 301
DECLARED_SECTION_COUNT = 3
MEASURED_SECTION_RATE = 2.0
DECLARED_DURATION_MARGIN = 1.5
RECORDED_USAGE_INPUT = 12
RESERVED_USAGE_OUTPUT = 20
LONG_FAILED_REPLY_CHARACTERS = 53018
STANDIN_ROUTE = "standin"
STANDIN_EDGE = "newest"
STANDIN_MODEL = f"{STANDIN_ROUTE}:model"
STANDIN_REQUESTED_MODEL = f"{STANDIN_ROUTE}:requested"
TEST_RECORD_DIRECTORY_NAME = "record"
TEST_REQUEST_TIMEOUT_SECONDS = 600
TEST_DEADLINE_GRACE_SECONDS = 60
TEST_RESERVED_METERED_USD = 0.5
TEST_ESTIMATED_METERED_USD = 0.01
TEST_METERED_OUTPUT_TOKENS = 50
TEST_METERED_BUDGET_USD = 1.0
RECORDED_FASTEST_SECONDS = 175
RECORDED_SECTION_COUNT = 400
MARGIN_ROOM_SECONDS = 30
SLOW_PRIOR_SECTION_RATE = 0.5
ZERO_MEASURED_USD = 0.0
PARTIAL_ANTHROPIC_OUTPUT_TOKENS = 1
FIRST_ROW_CAP_SHARE = 0.75
PREVIOUS_LONG_CALL_WORDING_IDENTITY = "earlier-wording"
NUMBERED_START = 4213
NUMBERED_OUTPUT_CEILING = 1000
NUMBERED_TOKENS_PER_LINE = 10
NUMBERED_FIRST_SECONDS = 1
NUMBERED_SECOND_SECONDS = 250


def test_numbered_long_call_two_stage_ceiling(folder):
    from spendguard.analyze.measurement import reliability
    from spendguard.store.reference_data import model_catalog
    request = evidence_lane_request(folder, paragraphs=3, duration_margin_factor=2,
                                    output_headroom_share=0.1)
    prompts = []

    def standin_call(_request, prompt):
        prompts.append(prompt)
        count = int(prompt.split(" numbered lines", 1)[0].removeprefix("Write "))
        start = int(prompt.split("numbered from ", 1)[1].split(" to ", 1)[0])
        reply = "\n".join(f"{number}. sentence" for number in range(start, start + count))
        return {"text": reply, "executor": request["route"], "model": STANDIN_MODEL,
                "used_model": STANDIN_REQUESTED_MODEL,
                "out_tok": count * NUMBERED_TOKENS_PER_LINE}, None

    clock = iter((0, NUMBERED_FIRST_SECONDS, NUMBERED_FIRST_SECONDS,
                  NUMBERED_FIRST_SECONDS + NUMBERED_SECOND_SECONDS))
    with patch("random.SystemRandom") as random_source, \
            patch.object(model_catalog, "published_ceiling", return_value=NUMBERED_OUTPUT_CEILING) as ceiling_lookup, \
            patch.object(reliability, "_call_acceptance_route", side_effect=standin_call), \
            patch.object(reliability, "time", SimpleNamespace(monotonic=clock.__next__)):
        random_source.return_value.randint.return_value = NUMBERED_START
        outcome = reliability.check_long_call_is_delivered(request)
    assert len(prompts) == 2
    assert ceiling_lookup.call_args.args == (STANDIN_MODEL.split(":", 1)[-1],)
    assert all(re.search(r"\b[0-9a-f]{32}\b", prompt) is None for prompt in prompts)
    assert outcome["state"] == "passed" and "no single reply" in outcome["detail"]
    assert outcome["evidence"]["published_output_ceiling"] == NUMBERED_OUTPUT_CEILING
    assert outcome["evidence"]["decision_rule"] == "ceiling_bound_whole"
    assert outcome["evidence"]["calls"][0]["lines_requested"] == 3
    assert outcome["evidence"]["calls"][1]["lines_requested"] == 90



def evidence_lane_request(folder, **arguments):
    return {"id": f"long-call-delivered/plan_lane:{STANDIN_ROUTE}/{STANDIN_EDGE}", "route_kind": "plan_lane",
            "route": STANDIN_ROUTE, "record_directory": str(Path(folder) / TEST_RECORD_DIRECTORY_NAME),
            "arguments": {"timeout_s": TEST_REQUEST_TIMEOUT_SECONDS, "minimum_seconds": MINIMUM_DURATION_SECONDS,
                          "deadline_grace_seconds": TEST_DEADLINE_GRACE_SECONDS,
                          "paragraphs": DECLARED_SECTION_COUNT, "first_line_count": DECLARED_SECTION_COUNT,
                          "output_headroom_share": 0.1,
                          "duration_margin_factor": DECLARED_DURATION_MARGIN, **arguments}}


def test_failed_reply_is_complete_private_and_hashed(folder):
    from spendguard.analyze.measurement import reliability
    from spendguard.platform.distribution import render_acceptance_attestation
    request = evidence_lane_request(folder)
    for reply in ("unmarked one-line answer", "x" * LONG_FAILED_REPLY_CHARACTERS):
        with patch("random.SystemRandom") as random_source, \
                patch.object(reliability, "_call_acceptance_route", return_value=({"text": reply}, None)):
            random_source.return_value.randint.return_value = LIVE_EVIDENCE_ECHO_MARKER
            result = reliability.check_route_answers(request)
        assert result["state"] == "failed"
        evidence = result["evidence"]
        saved = Path(evidence["reply_path"])
        assert saved.is_file() and saved.read_text() == reply
        assert evidence["reply_sha256"] == hashlib.sha256(reply.encode()).hexdigest()
        assert saved.is_relative_to(request["record_directory"])
        assert reply not in json.dumps(result)
        tag = render_acceptance_attestation({"commit": STANDIN_ROUTE, "wheel_content_sha256": STANDIN_ROUTE,
                                             "results": {request["id"]: {**result, "measured_at": STANDIN_ROUTE}},
                                             "waivers": []})
        assert reply not in tag and "reply_path" not in tag


def test_route_answer_requires_the_exact_echo_marker(folder):
    from spendguard.analyze.measurement import reliability
    request = evidence_lane_request(folder)
    for reply, expected in (("I cannot output that exact token", "failed"),
                            (str(LIVE_EVIDENCE_INCORRECT_MARKER + 1), "failed"),
                            (f"1{LIVE_EVIDENCE_INCORRECT_MARKER}", "failed"),
                            (f"The answer is {LIVE_EVIDENCE_ECHO_MARKER}.", "failed"),
                            (str(LIVE_EVIDENCE_ECHO_MARKER), "passed")):
        with patch("random.SystemRandom") as random_source, \
                patch.object(reliability, "_call_acceptance_route", return_value=({"text": reply,
                                                                                    "executor": request["route"]}, None)):
            random_source.return_value.randint.return_value = LIVE_EVIDENCE_ECHO_MARKER
            outcome = reliability.check_route_answers(request)
        assert outcome["state"] == expected, (reply, outcome)
    assert str(LIVE_EVIDENCE_ECHO_MARKER) in reliability.acceptance_answer_prompt(LIVE_EVIDENCE_ECHO_MARKER)
    assert "Repeat" in reliability.acceptance_answer_prompt(LIVE_EVIDENCE_ECHO_MARKER)


def test_numbered_lines_match_the_delivered_shape(folder):
    from spendguard.analyze.measurement import reliability
    request = evidence_lane_request(folder, first_line_count=DECLARED_SECTION_COUNT)
    whole = "\n".join(f"**{number})** sentence" for number in range(NUMBERED_START, NUMBERED_START + DECLARED_SECTION_COUNT))
    prompts = []

    def measured(reply, finish_reason=None):
        clock = iter((0, RECORDED_DURATION_SECONDS))
        def standin_call(_request, prompt):
            prompts.append(prompt)
            return {"text": reply, "executor": request["route"], "finish_reason": finish_reason}, None
        with patch("random.SystemRandom") as random_source, \
                patch.object(reliability, "_call_acceptance_route", side_effect=standin_call), \
                patch.object(reliability, "time", SimpleNamespace(monotonic=clock.__next__)):
            random_source.return_value.randint.return_value = NUMBERED_START
            return reliability.check_long_call_is_delivered(request)

    assert measured(whole)["state"] == "passed"
    assert measured(whole, finish_reason="length")["state"] == "failed"
    assert measured("\n\n".join(f"{number}: sentence" for number in range(
        NUMBERED_START, NUMBERED_START + DECLARED_SECTION_COUNT)))["state"] == "passed"
    # A model's opening sentence, heading or dash style says nothing about whether the reply arrived whole.
    dashed = "\n".join(f"{number} - sentence" for number in range(
        NUMBERED_START, NUMBERED_START + DECLARED_SECTION_COUNT))
    assert measured(f"Here are the lines you asked for:\n\n## Timekeeping\n{dashed}")["state"] == "passed"
    for reply in (whole.replace(f"{NUMBERED_START + 1})", f"{NUMBERED_START + 2})"),
                  whole + f"\n{NUMBERED_START + DECLARED_SECTION_COUNT}. extra",
                  whole.rsplit("\n", 1)[0],
                  whole.replace(f"{NUMBERED_START})", f"{NUMBERED_START + 1})"),
                  whole.replace(f"{NUMBERED_START})", f"0{NUMBERED_START})"),
                  whole.replace(" sentence", " **"),
                  whole.replace("\n", " ")):
        result = measured(reply)
        assert result["state"] == "failed", reply
        assert Path(result["evidence"]["reply_path"]).read_text() == reply
    assert "numbered from" in prompts[0] and EVIDENCE_MARKER not in prompts[0]
    assert "max_tokens" not in prompts[0]


def test_fast_long_call_second_reply_rules(folder):
    from spendguard.analyze.measurement import reliability
    from spendguard.store.reference_data import model_catalog
    request = evidence_lane_request(folder, first_line_count=DECLARED_SECTION_COUNT)

    def measured(second_duration, ceiling, finish_reason=None, token_count_known=True):
        clock = iter((0, NUMBERED_FIRST_SECONDS, NUMBERED_FIRST_SECONDS,
                      NUMBERED_FIRST_SECONDS + second_duration))
        calls = []
        def standin_call(_request, prompt):
            count = int(prompt.split(" numbered lines", 1)[0].removeprefix("Write "))
            reply = "\n".join(f"{number}. sentence" for number in range(NUMBERED_START, NUMBERED_START + count))
            calls.append(reply)
            return {"text": reply, "executor": request["route"], "model": STANDIN_MODEL,
                    "out_tok": count * NUMBERED_TOKENS_PER_LINE if token_count_known else None,
                    "finish_reason": finish_reason if len(calls) == 2 else None}, None
        with patch("random.SystemRandom") as random_source, \
                patch.object(model_catalog, "published_ceiling", return_value=ceiling), \
                patch.object(reliability, "_call_acceptance_route", side_effect=standin_call), \
                patch.object(reliability, "time", SimpleNamespace(monotonic=clock.__next__)):
            random_source.return_value.randint.return_value = NUMBERED_START
            return reliability.check_long_call_is_delivered(request), calls

    long, calls = measured(RECORDED_DURATION_SECONDS, NUMBERED_OUTPUT_CEILING)
    assert long["state"] == "passed" and len(calls) == 2
    assert long["evidence"]["decision_rule"] == "second_whole_over_minimum"
    assert all(Path(call["reply_path"]).read_text() == reply for call, reply in zip(
        long["evidence"]["calls"], calls, strict=True))
    unknown, calls = measured(NUMBERED_SECOND_SECONDS, None)
    assert unknown["state"] == "not_evaluated" and len(calls) == 2
    unknown_tokens, calls = measured(NUMBERED_SECOND_SECONDS, NUMBERED_OUTPUT_CEILING, token_count_known=False)
    assert unknown_tokens["state"] == "not_evaluated" and len(calls) == 2
    too_small, calls = measured(NUMBERED_SECOND_SECONDS, 1)
    assert too_small["state"] == "not_evaluated" and len(calls) == 1
    cut, calls = measured(NUMBERED_SECOND_SECONDS, NUMBERED_OUTPUT_CEILING, finish_reason="length")
    assert cut["state"] == "failed" and len(calls) == 2


def test_long_call_sizes_from_recorded_route_rate_with_margin(folder):
    from spendguard.analyze.measurement import reliability
    from spendguard.platform import distribution
    from spendguard.store.reference_data import model_catalog
    request = evidence_lane_request(folder, measured_lines_per_second=MEASURED_SECTION_RATE,
                                    measured_tokens_per_line=NUMBERED_TOKENS_PER_LINE, measured_model=STANDIN_MODEL)
    seen = []

    def reply(prompt):
        seen.append(prompt)
        return {"text": "no numbered sections"}

    clock = iter((0, RECORDED_DURATION_SECONDS))
    with patch("random.SystemRandom") as random_source, \
            patch.object(model_catalog, "published_ceiling", return_value=NUMBERED_OUTPUT_CEILING), \
            patch.object(reliability, "_call_acceptance_route", side_effect=lambda _request, prompt: (reply(prompt), None)), \
            patch.object(reliability, "time", SimpleNamespace(monotonic=clock.__next__)):
        random_source.return_value.randint.return_value = NUMBERED_START
        reliability.check_long_call_is_delivered(request)
    requested = int(seen[0].split(" numbered lines", 1)[0].removeprefix("Write "))
    assert requested == 90
    assert "max_tokens" not in seen[0]
    with patch.object(model_catalog, "published_ceiling", return_value=1), \
            patch.object(reliability, "_call_acceptance_route") as blocked_call:
        too_small = reliability.check_long_call_is_delivered(request)
    assert too_small["state"] == "not_evaluated"
    blocked_call.assert_not_called()

    row = {"id": request["id"], "python_edge": STANDIN_EDGE}
    promise = SimpleNamespace(phase="before_publish", arguments=request["arguments"])
    prior = {row["id"]: {"evidence": {"lines_requested": int(MINIMUM_DURATION_SECONDS * MEASURED_SECTION_RATE),
                                      "elapsed_s": MINIMUM_DURATION_SECONDS,
                                      "out_tok": int(MINIMUM_DURATION_SECONDS * MEASURED_SECTION_RATE * NUMBERED_TOKENS_PER_LINE),
                                      "model": STANDIN_MODEL,
                                      "long_call_wording_identity": getattr(reliability, "acceptance_long_call_wording_identity",
                                                                             lambda: "future-wording")()}}}
    with patch.object(distribution, "run_acceptance_check", return_value={"state": "passed"}) as run_check:
        distribution.perform_acceptance_row(row, promise, {STANDIN_EDGE: STANDIN_ROUTE}, Path(folder), STANDIN_ROUTE,
                                            prior_results=prior)
    assert run_check.call_args.kwargs["measured_lines_per_second"] == MEASURED_SECTION_RATE
    assert run_check.call_args.kwargs["measured_tokens_per_line"] == NUMBERED_TOKENS_PER_LINE
    assert run_check.call_args.kwargs["measured_model"] == STANDIN_MODEL
    prior[row["id"]]["evidence"].pop("long_call_wording_identity")
    with patch.object(distribution, "run_acceptance_check", return_value={"state": "passed"}) as run_check:
        distribution.perform_acceptance_row(row, promise, {STANDIN_EDGE: STANDIN_ROUTE}, Path(folder), STANDIN_ROUTE,
                                            prior_results=prior)
    assert "measured_lines_per_second" not in run_check.call_args.kwargs
    prior[row["id"]]["evidence"]["long_call_wording_identity"] = PREVIOUS_LONG_CALL_WORDING_IDENTITY
    with patch.object(distribution, "run_acceptance_check", return_value={"state": "passed"}) as run_check:
        distribution.perform_acceptance_row(row, promise, {STANDIN_EDGE: STANDIN_ROUTE}, Path(folder), STANDIN_ROUTE,
                                            prior_results=prior)
    assert "measured_lines_per_second" not in run_check.call_args.kwargs


def test_long_call_first_run_margin_and_prior_rate_can_reduce_request(folder):
    from spendguard.platform import distribution
    promise = next(item for item in distribution.load_acceptance_promises() if item.id == "long-call-delivered")
    arguments = promise.arguments
    assert arguments["first_line_count"] == RECORDED_SECTION_COUNT
    assert arguments["first_line_count_rationale"]
    assert arguments["duration_margin_factor"] > 1 and arguments["duration_margin_rationale"]
    assert 0 < arguments["output_headroom_share"] < 1 and arguments["output_headroom_rationale"]
    assert promise.estimate["calls"] == 2
    assert promise.estimate["input_tokens"] > 0 and promise.estimate["output_tokens"] > 0
    assert promise.estimate["seconds"] >= 2 * arguments["timeout_s"]
    assert promise.check_timeout_s > promise.estimate["seconds"]


def test_broken_stream_is_unfinished_and_client_closed_stream_is_settled(folder):
    from spendguard.generate.spend_capture import realtime_spend_recorder as capture
    recorded = []

    def recorder(*args, **kwargs):
        recorded.append((args, kwargs))

    def broken():
        yield SimpleNamespace(choices=[])
        raise ConnectionError("transport broke")

    def closed():
        yield SimpleNamespace(choices=[])
        yield SimpleNamespace(choices=[])

    for stream, close_early in ((broken(), False), (closed(), True), (closed(), "proxy")):
        proxy = capture._observe_stream(stream, STANDIN_MODEL, {"stream": True},
                                        lambda _kw: (None, RECORDED_USAGE_INPUT, RESERVED_USAGE_OUTPUT),
                                        0, False, record_rt=recorder)
        reader = iter(proxy)
        next(reader)
        if close_early == "proxy":
            proxy.close()
        elif close_early:
            reader.close()
        else:
            try:
                next(reader)
            except ConnectionError:
                pass
            else:
                raise AssertionError("broken transport was hidden")
        if close_early:
            assert recorded[-1][1].get("partial_usage") is False
            assert recorded[-1][1]["basis"] == capture.budget_basis_estimate()
            assert recorded[-1][1]["finish"] == "client_closed"
            assert recorded[-1][0][3] == RESERVED_USAGE_OUTPUT
        else:
            assert recorded[-1][1].get("partial_usage") is True
            assert recorded[-1][0][3] is None


def stream_finality_event_cases():
    """Return completed and still-running event sequences for the supported stream shapes."""
    finish = SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop")])
    chat_usage = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=RECORDED_USAGE_INPUT,
                                                        completion_tokens=RESERVED_USAGE_OUTPUT))
    running = SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=RECORDED_USAGE_INPUT,
                                                                completion_tokens=RESERVED_USAGE_OUTPUT))
    anthropic_start = SimpleNamespace(message=SimpleNamespace(usage=SimpleNamespace(
        input_tokens=RECORDED_USAGE_INPUT, output_tokens=PARTIAL_ANTHROPIC_OUTPUT_TOKENS)))
    anthropic_stop = SimpleNamespace(delta=SimpleNamespace(stop_reason="end_turn"),
                                     usage=SimpleNamespace(output_tokens=RESERVED_USAGE_OUTPUT))
    response_complete = SimpleNamespace(type="response.completed", response=SimpleNamespace(
        usage=SimpleNamespace(input_tokens=RECORDED_USAGE_INPUT, output_tokens=RESERVED_USAGE_OUTPUT)))
    complete_cases = ((finish, chat_usage), (running, finish, chat_usage),
                      (anthropic_start, anthropic_stop), (response_complete,))
    anthropic_stop_without_usage = SimpleNamespace(delta=SimpleNamespace(stop_reason="end_turn"))
    response_running = SimpleNamespace(type="response.in_progress", response=SimpleNamespace(
        usage=SimpleNamespace(input_tokens=RECORDED_USAGE_INPUT, output_tokens=RESERVED_USAGE_OUTPUT)))
    response_stop_without_usage = SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None))
    partial_cases = ((finish,), (running, finish), (anthropic_start, anthropic_stop_without_usage),
                     (response_running, response_stop_without_usage))
    return complete_cases, partial_cases


def test_stream_read_to_its_end_is_settled_when_usage_came_before_the_finish(folder):
    from spendguard.generate.spend_capture import realtime_spend_recorder as capture
    running = SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=RECORDED_USAGE_INPUT,
                                                                completion_tokens=RESERVED_USAGE_OUTPUT))
    finish = SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop")])

    def record_exhausted_stream(chunks):
        calls = []
        proxy = capture._observe_stream(iter(chunks), STANDIN_MODEL, {"stream": True},
                                        lambda _kw: (None, RECORDED_USAGE_INPUT, RESERVED_USAGE_OUTPUT),
                                        0, False, record_rt=lambda *args, **kw: calls.append((args, kw)))
        assert list(proxy) == list(chunks)
        assert len(calls) == 1
        return calls[0]

    args, kw = record_exhausted_stream((running, finish))
    assert args[3] == RESERVED_USAGE_OUTPUT and kw["partial_usage"] is False
    assert kw["basis"] == capture.budget_basis_billed()
    args, kw = record_exhausted_stream((running,))
    assert args[3] is None and kw["partial_usage"] is True


def test_final_stream_usage_survives_close_and_transport_errors(folder):
    from spendguard.generate.spend_capture import realtime_spend_recorder as capture
    complete_cases, partial_cases = stream_finality_event_cases()

    def record_interrupted_stream_usage(chunks, ending):
        calls = []

        def sync_interrupted_stream_chunks():
            yield from chunks
            if ending == "error":
                raise ConnectionError("transport broke")
            yield SimpleNamespace(choices=[])

        proxy = capture._observe_stream(sync_interrupted_stream_chunks(), STANDIN_MODEL, {"stream": True},
                                        lambda _kw: (None, RECORDED_USAGE_INPUT, RESERVED_USAGE_OUTPUT),
                                        0, False, record_rt=lambda *args, **kw: calls.append((args, kw)))
        reader = iter(proxy)
        for _ in chunks:
            next(reader)
        if ending == "error":
            try:
                next(reader)
            except ConnectionError:
                pass
            else:
                raise AssertionError("transport error was hidden")
        elif ending == "reader_close":
            reader.close()
        else:
            proxy.close()
        assert len(calls) == 1
        return calls[0]

    for chunks in complete_cases:
        for ending in ("error", "reader_close", "proxy_close"):
            args, kw = record_interrupted_stream_usage(chunks, ending)
            assert args[3] == RESERVED_USAGE_OUTPUT and kw.get("partial_usage") is False
            assert kw["basis"] == capture.budget_basis_billed()
    for chunks in partial_cases:
        args, kw = record_interrupted_stream_usage(chunks, "reader_close")
        assert args[3] is not None and kw["partial_usage"] is False
        assert kw["basis"] == capture.budget_basis_estimate()
        assert kw["finish"] == "client_closed"


def test_final_stream_usage_survives_async_close_and_error(folder):
    from spendguard.generate.spend_capture import realtime_spend_recorder as capture
    complete_cases, partial_cases = stream_finality_event_cases()

    async def exercise_async_interrupted_stream(chunks, ending):
        calls = []

        async def async_interrupted_stream_chunks():
            for chunk in chunks:
                yield chunk
            if ending == "error":
                raise ConnectionError("transport broke")
            yield SimpleNamespace(choices=[])

        proxy = capture._observe_stream(async_interrupted_stream_chunks(), STANDIN_MODEL, {"stream": True},
                                        lambda _kw: (None, RECORDED_USAGE_INPUT, RESERVED_USAGE_OUTPUT),
                                        0, True, record_rt=lambda *args, **kw: calls.append((args, kw)))
        reader = proxy.__aiter__()
        for _ in chunks:
            await reader.__anext__()
        if ending == "error":
            try:
                await reader.__anext__()
            except ConnectionError:
                pass
            else:
                raise AssertionError("transport error was hidden")
        else:
            await reader.aclose()
        assert len(calls) == 1
        return calls[0]

    for chunks in complete_cases:
        for ending in ("error", "reader_close"):
            args, kw = asyncio.run(exercise_async_interrupted_stream(chunks, ending))
            assert args[3] == RESERVED_USAGE_OUTPUT and kw["partial_usage"] is False
            assert kw["basis"] == capture.budget_basis_billed()
    for chunks in partial_cases:
        args, kw = asyncio.run(exercise_async_interrupted_stream(chunks, "reader_close"))
        assert args[3] is not None and kw["partial_usage"] is False
        assert kw["basis"] == capture.budget_basis_estimate()
        assert kw["finish"] == "client_closed"


def test_zero_paid_usage_keeps_cap_reservation_and_separate_measurement(folder):
    from spendguard.platform import distribution
    from spendguard.store import reference_data
    rows = [item for item in distribution.acceptance_rows(distribution.RELEASE_ACCEPTANCE_BEFORE_PUBLISH)
            if item["route_kind"] == "metered_provider"]
    first, second = rows[:2]
    bounds = [TEST_RESERVED_METERED_USD, TEST_RESERVED_METERED_USD]
    estimates = {"rows": [{"id": row["id"], "max_metered_usd": bound,
                           "paid_call_bounds": [bound], "model": STANDIN_MODEL,
                           "output_tokens": TEST_METERED_OUTPUT_TOKENS}
                          for row, bound in zip((first, second), bounds, strict=True)]}
    reached = []

    def measure_zero_priced_paid_call(row, *_args):
        reached.append(row["id"])
        return {**row, "state": "passed", "evidence": {"in_tok": RECORDED_USAGE_INPUT,
                                                        "out_tok": RESERVED_USAGE_OUTPUT}}

    with patch.object(distribution, "prepare_acceptance_environment", return_value=STANDIN_ROUTE), \
            patch.object(distribution, "retire_acceptance_environment"), \
            patch.object(distribution, "perform_acceptance_row", side_effect=measure_zero_priced_paid_call), \
            patch.object(reference_data, "realtime_cost", return_value=ZERO_MEASURED_USD):
        results = distribution.perform_acceptance_rows((first, second),
            {item.id: item for item in distribution.load_acceptance_promises()},
            wheel=Path(folder) / "wheel", pythons={first["python_edge"]: {"version": STANDIN_ROUTE}},
            version=STANDIN_ROUTE, max_metered_usd=TEST_METERED_BUDGET_USD * FIRST_ROW_CAP_SHARE,
            estimates=estimates)
    assert reached == [first["id"]]
    assert results[first["id"]]["reserved_metered_usd"] == bounds[0]
    assert results[first["id"]]["measured_metered_usd"] is None
    assert results[first["id"]]["metered_usd"] is None
    assert results[second["id"]]["state"] == "not_evaluated"


def test_proven_presend_refusal_is_the_only_measured_zero(folder):
    from spendguard.analyze.measurement import reliability
    from spendguard.platform import distribution
    row = next(item for item in distribution.acceptance_rows(distribution.RELEASE_ACCEPTANCE_BEFORE_PUBLISH)
               if item["route_kind"] == "metered_provider")
    request = {**row, "arguments": {"timeout_s": TEST_REQUEST_TIMEOUT_SECONDS}}
    with patch.object(reliability, "acceptance_provider_model", return_value=None):
        refusal = reliability.check_route_answers(request)
    assert refusal["state"] == "not_evaluated"
    assert refusal["evidence"] == {"vendor_reached": False}
    estimate = {"id": row["id"], "max_metered_usd": TEST_RESERVED_METERED_USD,
                "paid_call_bounds": [TEST_RESERVED_METERED_USD], "model": STANDIN_MODEL,
                "output_tokens": TEST_METERED_OUTPUT_TOKENS}
    with patch.object(distribution, "prepare_acceptance_environment", return_value=STANDIN_ROUTE), \
            patch.object(distribution, "retire_acceptance_environment"), \
            patch.object(distribution, "perform_acceptance_row", return_value={**row, **refusal}):
        results = distribution.perform_acceptance_rows([row],
            {item.id: item for item in distribution.load_acceptance_promises()},
            wheel=Path(folder) / "wheel", pythons={row["python_edge"]: {"version": STANDIN_ROUTE}},
            version=STANDIN_ROUTE, max_metered_usd=TEST_METERED_BUDGET_USD,
            estimates={"rows": [estimate]})
    assert results[row["id"]]["reserved_metered_usd"] == ZERO_MEASURED_USD
    assert results[row["id"]]["measured_metered_usd"] == ZERO_MEASURED_USD
    assert results[row["id"]]["metered_usd"] == ZERO_MEASURED_USD


def test_cutoff_breaks_transport_under_reader(folder):
    from spendguard.analyze.measurement import reliability
    from spendguard.manage.admission import billed_ceiling_scope

    class BreakableResponse:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    class BreakableStream:
        def __init__(self):
            self.response = BreakableResponse()
            self.reads = 0

        def __iter__(self):
            return self

        def __next__(self):
            self.reads += 1
            if self.response.closed:
                raise ConnectionError("connection broke during read")
            return SimpleNamespace(choices=[])

        def close(self):
            pass

    stream = BreakableStream()
    request = evidence_lane_request(folder)
    request["uses"] = {"openai_compatible_client": lambda *_: SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=lambda **_kw: stream))),
        "output_token_limit_parameter": lambda _model: "max_completion_tokens"}
    request["arguments"]["output_tokens"] = RESERVED_USAGE_OUTPUT
    with patch.object(billed_ceiling_scope, "acceptance_single_send_scope", return_value=nullcontext()):
        assert reliability._cut_off_metered_reply(STANDIN_ROUTE, STANDIN_MODEL, request) is True
    assert stream.response.closed and stream.reads > 1


def test_estimate_declares_missing_key_protection_and_unserved_model(folder):
    from spendguard.platform import distribution
    from spendguard.analyze.measurement import reliability
    rows = distribution.acceptance_rows(distribution.RELEASE_ACCEPTANCE_BEFORE_PUBLISH)
    promises = {promise.id: promise for promise in distribution.load_acceptance_promises()}
    metered = next(row for row in rows if row["route_kind"] == "metered_provider")
    lane = next(row for row in rows if row["route_kind"] == "plan_lane")
    with patch.object(reliability.config, "api_key", return_value=None):
        estimate = distribution.estimate_acceptance_row(metered, promises[metered["promise"]])
    assert estimate["runnable"] is False and "key" in estimate["unavailable_reason"]
    report = {"state": "estimate", "commit": STANDIN_ROUTE, "phase": distribution.RELEASE_ACCEPTANCE_BEFORE_PUBLISH,
              "pythons": {}, "estimate": {"rows": [estimate], "calls": estimate["calls"],
              "metered_usd": estimate["metered_usd"], "max_metered_usd": estimate["max_metered_usd"],
              "known_max_metered_usd": estimate["max_metered_usd"], "plan_usd": None,
              "unpriced_rows": [], "expected_wall_seconds": estimate["seconds"]}, "not_applicable": []}
    assert "cannot run" in distribution.render_release_acceptance(report)
    with patch.object(reliability.config, "shed_lanes", return_value={lane["route"]}):
        estimate = distribution.estimate_acceptance_row(lane, promises[lane["promise"]])
    assert estimate["runnable"] is False and "protected" in estimate["unavailable_reason"]
    with patch.object(reliability.config, "shed_lanes", return_value=set()), \
            patch("spendguard.store.reference_data.route_lane_base", return_value=STANDIN_MODEL), \
            patch("spendguard.store.reference_data.reference_data_accessors.resolve_lane_unserved_ids",
                  return_value=[STANDIN_MODEL]):
        estimate = distribution.estimate_acceptance_row(lane, promises[lane["promise"]])
    assert estimate["runnable"] is False and "unserved" in estimate["unavailable_reason"], estimate


def test_estimate_follows_the_listed_successor_of_an_unserved_lane_model(folder):
    from spendguard.platform import distribution
    from spendguard.analyze.measurement import reliability
    from spendguard.store.reference_data import model_catalog, reference_data_accessors
    retired, record = next((name, record) for name, record in model_catalog.all_records().items()
                           if (record.get("successor") or {}).get("scope") == model_catalog.CATALOG_PLAN_LANE_SUCCESSOR_SCOPE
                           and record.get("provider") == "gemini")
    retired = record.get("metered_id") or retired.split("/", 1)[-1]
    successor = record["successor"]["id"]
    promises = {promise.id: promise for promise in distribution.load_acceptance_promises()}
    rows = [row for row in distribution.acceptance_rows(distribution.RELEASE_ACCEPTANCE_BEFORE_PUBLISH)
            if row["route"] == record["provider"] and row["route_kind"] in ("plan_lane", "agentic_plan_lane")]
    assert rows
    tiered = f"{successor}-low"
    for requested, listing, runnable in ((f"{retired}-low", [tiered], True),
                                         (retired, [tiered], True),
                                         (f"{retired}-low", ["another-model-low"], False)):
        with patch.object(reliability.config, "shed_lanes", return_value=set()), \
                patch("spendguard.store.reference_data.route_lane_base", return_value=requested), \
                patch("spendguard.store.reference_data.resolve_lane_unserved_ids", return_value=[requested]), \
                patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=[requested]), \
                patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=listing), \
                patch.object(reliability._execution_accessors, "resolve_call",
                             return_value={"text": str(LIVE_EVIDENCE_ECHO_MARKER), "executor": record["provider"]}) as called:
            for row in rows:
                estimate = distribution.estimate_acceptance_row(row, promises[row["promise"]])
                assert estimate["runnable"] is runnable, (row["id"], listing, estimate)
                if runnable:
                    assert estimate["model"] == f"{record['provider']}:{tiered}"
                    assert estimate["requested_model"] == f"{record['provider']}:{requested}"
                    assert estimate["used_model"] == estimate["model"]
                    assert retired in estimate["note"] and tiered in estimate["note"]
                    assert estimate["plan_usd"] > 0
                if row["route_kind"] != "plan_lane":
                    continue
                request = {**row, "arguments": {"timeout_s": TEST_REQUEST_TIMEOUT_SECONDS}}
                result, unavailable = reliability._call_acceptance_route(request, "question")
                if runnable:
                    assert unavailable is None, unavailable
                    assert called.call_args.args[:2] == (f"{record['provider']}:{tiered}", "question")
                    assert called.call_args.kwargs["no_substitution"] is True
                    assert result["requested_model"] == estimate["requested_model"]
                    assert result["used_model"] == estimate["used_model"]
                else:
                    assert result is None and unavailable["vendor_reached"] is False


def test_unreached_vendor_has_reservation_but_no_measured_spend(folder):
    from spendguard.platform import distribution
    rows = distribution.acceptance_rows(distribution.RELEASE_ACCEPTANCE_BEFORE_PUBLISH)
    row = next(item for item in rows if item["route_kind"] == "metered_provider")
    promises = {promise.id: promise for promise in distribution.load_acceptance_promises()}
    estimate = {"id": row["id"], "runnable": True, "max_metered_usd": TEST_RESERVED_METERED_USD,
                "metered_usd": TEST_ESTIMATED_METERED_USD, "output_tokens": TEST_METERED_OUTPUT_TOKENS,
                "paid_call_bounds": [TEST_RESERVED_METERED_USD]}
    with patch.object(distribution, "prepare_acceptance_environment", return_value=STANDIN_ROUTE), \
            patch.object(distribution, "retire_acceptance_environment"), \
            patch.object(distribution, "perform_acceptance_row", side_effect=lambda item, *_args, **_kwargs: {
                **item, "state": "not_evaluated", "detail": "not sent", "evidence": {}}):
        results = distribution.perform_acceptance_rows([row], promises, wheel=Path(folder) / "wheel",
            pythons={row["python_edge"]: {"version": STANDIN_ROUTE}}, version=STANDIN_ROUTE,
            max_metered_usd=TEST_METERED_BUDGET_USD, estimates={"rows": [estimate]})
    result = results[row["id"]]
    assert result["reserved_metered_usd"] == estimate["max_metered_usd"]
    assert result["measured_metered_usd"] is None
    assert result.get("metered_usd") is None


LIVE_EVIDENCE_CASES = (
    test_numbered_long_call_two_stage_ceiling,
    test_failed_reply_is_complete_private_and_hashed,
    test_route_answer_requires_the_exact_echo_marker,
    test_numbered_lines_match_the_delivered_shape,
    test_fast_long_call_second_reply_rules,
    test_long_call_sizes_from_recorded_route_rate_with_margin,
    test_long_call_first_run_margin_and_prior_rate_can_reduce_request,
    test_broken_stream_is_unfinished_and_client_closed_stream_is_settled,
    test_stream_read_to_its_end_is_settled_when_usage_came_before_the_finish,
    test_final_stream_usage_survives_close_and_transport_errors,
    test_final_stream_usage_survives_async_close_and_error,
    test_zero_paid_usage_keeps_cap_reservation_and_separate_measurement,
    test_proven_presend_refusal_is_the_only_measured_zero,
    test_cutoff_breaks_transport_under_reader,
    test_estimate_declares_missing_key_protection_and_unserved_model,
    test_estimate_follows_the_listed_successor_of_an_unserved_lane_model,
    test_unreached_vendor_has_reservation_but_no_measured_spend,
)


if __name__ == "__main__":
    failures = []
    for case in LIVE_EVIDENCE_CASES:
        with TemporaryDirectory(prefix="live-acceptance-case-") as folder:
            try:
                case(folder)
            except Exception:
                traceback.print_exc()
                failures.append(case.__name__)
        print(f"[{'FAIL' if case.__name__ in failures else 'PASS'}] {case.__name__}")
    sys.exit(bool(failures))
