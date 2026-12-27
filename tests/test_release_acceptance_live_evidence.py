"""Offline behavior proofs for the live release measurements and their private evidence."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-live-acceptance-")

from pathlib import Path
from contextlib import nullcontext
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import hashlib
import json
import math
import sys
import traceback


EVIDENCE_MARKER = "marker-proof"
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
TEST_RECORD_DIRECTORY_NAME = "record"
TEST_REQUEST_TIMEOUT_SECONDS = 600
TEST_DEADLINE_GRACE_SECONDS = 60
TEST_RESERVED_METERED_USD = 0.5
TEST_ESTIMATED_METERED_USD = 0.01
TEST_METERED_OUTPUT_TOKENS = 50
TEST_METERED_BUDGET_USD = 1.0


def evidence_lane_request(folder, **arguments):
    return {"id": f"long-call-delivered/plan_lane:{STANDIN_ROUTE}/{STANDIN_EDGE}", "route_kind": "plan_lane",
            "route": STANDIN_ROUTE, "record_directory": str(Path(folder) / TEST_RECORD_DIRECTORY_NAME),
            "arguments": {"timeout_s": TEST_REQUEST_TIMEOUT_SECONDS, "minimum_seconds": MINIMUM_DURATION_SECONDS,
                          "deadline_grace_seconds": TEST_DEADLINE_GRACE_SECONDS, "paragraphs": DECLARED_SECTION_COUNT,
                          "duration_margin_factor": DECLARED_DURATION_MARGIN, **arguments}}


def test_failed_reply_is_complete_private_and_hashed(folder):
    from spendguard.analyze.measurement import reliability
    from spendguard.platform.distribution import render_acceptance_attestation
    request = evidence_lane_request(folder)
    for reply in ("unmarked one-line answer", "x" * LONG_FAILED_REPLY_CHARACTERS):
        with patch.object(reliability, "_acceptance_marker", return_value=EVIDENCE_MARKER), \
                patch.object(reliability, "_call_acceptance_route", return_value=({"text": reply}, None)):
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


def test_long_reply_accepts_markup_but_rejects_missing_repeated_and_cut_sections(folder):
    from spendguard.analyze.measurement import reliability
    request = evidence_lane_request(folder)

    def measured(reply, finish_reason=None):
        clock = iter((0, RECORDED_DURATION_SECONDS))
        with patch.object(reliability, "_acceptance_marker", return_value=EVIDENCE_MARKER), \
                patch.object(reliability, "_call_acceptance_route", return_value=({"text": reply, "executor": request["route"],
                                                                                   "finish_reason": finish_reason}, None)), \
                patch.object(reliability, "time", SimpleNamespace(monotonic=clock.__next__)):
            return reliability.check_long_call_is_delivered(request)

    delivered_count = math.ceil(DECLARED_SECTION_COUNT * DECLARED_DURATION_MARGIN)
    whole = "\n".join(f"### **{number}.** **{EVIDENCE_MARKER}** content"
                      for number in range(1, delivered_count + 1))
    assert measured(whole)["state"] == "passed"
    assert measured(whole, finish_reason="length")["state"] == "failed"
    for reply in (whole.replace(f"2.** **{EVIDENCE_MARKER}", "2.** **missing"),
                  whole + f"\n{delivered_count}. {EVIDENCE_MARKER} again",
                  whole.rsplit("\n", 1)[0], whole.replace("\n", " "),
                  "x" * LONG_FAILED_REPLY_CHARACTERS):
        result = measured(reply)
        assert result["state"] == "failed"
        assert Path(result["evidence"]["reply_path"]).read_text() == reply


def test_long_call_sizes_from_recorded_route_rate_with_margin(folder):
    from spendguard.analyze.measurement import reliability
    from spendguard.platform import distribution
    request = evidence_lane_request(folder, measured_sections_per_second=MEASURED_SECTION_RATE)
    seen = []

    def reply(prompt):
        seen.append(prompt)
        return {"text": "no numbered sections"}

    clock = iter((0, RECORDED_DURATION_SECONDS))
    with patch.object(reliability, "_acceptance_marker", return_value=EVIDENCE_MARKER), \
            patch.object(reliability, "_call_acceptance_route", side_effect=lambda _request, prompt: (reply(prompt), None)), \
            patch.object(reliability, "time", SimpleNamespace(monotonic=clock.__next__)):
        reliability.check_long_call_is_delivered(request)
    requested = int(seen[0].split(" numbered sections", 1)[0].removeprefix("Write "))
    assert requested >= MINIMUM_DURATION_SECONDS * MEASURED_SECTION_RATE * DECLARED_DURATION_MARGIN
    assert "max_tokens" not in seen[0]

    row = {"id": request["id"], "python_edge": STANDIN_EDGE}
    promise = SimpleNamespace(phase="before_publish", arguments=request["arguments"])
    prior = {row["id"]: {"evidence": {"sections_requested": int(MINIMUM_DURATION_SECONDS * MEASURED_SECTION_RATE),
                                      "elapsed_s": MINIMUM_DURATION_SECONDS}}}
    with patch.object(distribution, "run_acceptance_check", return_value={"state": "passed"}) as run_check:
        distribution.perform_acceptance_row(row, promise, {STANDIN_EDGE: STANDIN_ROUTE}, Path(folder), STANDIN_ROUTE,
                                            prior_results=prior)
    assert run_check.call_args.kwargs["measured_sections_per_second"] == MEASURED_SECTION_RATE


def test_broken_and_client_closed_streams_are_unfinished(folder):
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
        assert recorded[-1][1].get("partial_usage") is True
        assert recorded[-1][0][3] is None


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
    from spendguard.store.reference_data import route_lane_base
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
            patch("spendguard.store.reference_data.resolve_lane_unserved_ids",
                  return_value=[route_lane_base(lane["route"])]):
        estimate = distribution.estimate_acceptance_row(lane, promises[lane["promise"]])
    assert estimate["runnable"] is False and "unserved" in estimate["unavailable_reason"]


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
    test_failed_reply_is_complete_private_and_hashed,
    test_long_reply_accepts_markup_but_rejects_missing_repeated_and_cut_sections,
    test_long_call_sizes_from_recorded_route_rate_with_margin,
    test_broken_and_client_closed_streams_are_unfinished,
    test_cutoff_breaks_transport_under_reader,
    test_estimate_declares_missing_key_protection_and_unserved_model,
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
