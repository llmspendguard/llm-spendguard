"""An unfinished call is counted at a conservative estimate and never stops other work (offline, temporary ledger)."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-unfinished-call-contained-")

import contextlib
import datetime
import json
from contextlib import closing
from unittest.mock import patch

import anthropic
import httpx
import httpx2
import openai

from spendguard.analyze.measurement import guard
from spendguard.analyze.spend_reporting import receipt_tally
from spendguard.analyze.treasury import lane_value
from spendguard.generate.spend_capture import realtime_spend_recorder
from spendguard.interface import mcp_server
from spendguard.manage.admission import budget, budget_ledger_access, gate, intent_family_visibility
from spendguard.store.call_corpus import calls
from spendguard.store.configuration import config
from spendguard.store.money_ledger.ledger_writer import run_ledger_write
from spendguard.store.reference_data import model_catalog, pricing
from spendguard.store.spend_search import ledger_read

PROVIDER, MODEL = "anthropic", "claude-opus-4-8"
UNLISTED_MODEL = "model-no-catalogue-lists"
PAID_MODEL = "gpt-5-nano"
INPUT_TOKENS, OPENING_OUTPUT_TOKENS, FINAL_OUTPUT_TOKENS = 5000, 2, 900
UNFINISHED_CALLS = 100
PROJECTS = ("alpha", "beta", "gamma")
INTENTS = ("job-one", "job-two", "family:three", "family:four")
BACKENDS = ("sqlite", "memory")
ROOMY_CAP = 1_000_000.0
TOLERANCE = 1e-6
PROVIDER_REQUESTS = []


@contextlib.contextmanager
def _work_of(intent, project):
    """Run as one project's work under one intent."""
    with patch.object(budget_ledger_access, "_PROJECT", project), calls.context(intent=intent):
        yield


def _answer_paid_request(request):
    PROVIDER_REQUESTS.append(request.url.path)
    return httpx.Response(200, json={
        "id": "offline", "object": "chat.completion", "created": 1, "model": PAID_MODEL,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})


def _paid_call_refusal(intent="other-work", project="other-project"):
    """Send one gated SDK call to an offline transport; return the refusal text, or None when it was sent."""
    before = len(PROVIDER_REQUESTS)
    client = openai.OpenAI(api_key="offline", max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(_answer_paid_request)))
    try:
        with _work_of(intent, project):
            client.chat.completions.create(model=PAID_MODEL, max_completion_tokens=1,
                                           messages=[{"role": "user", "content": "hi"}])
    except gate.SpendGateRefused as refusal:
        assert len(PROVIDER_REQUESTS) == before, "a refused call reached the provider"
        return str(refusal)
    assert len(PROVIDER_REQUESTS) == before + 1
    return None


def _rows(sql, parameters=()):
    with closing(ledger_read.sqlite3.connect(f"file:{config.db_path()}?mode=ro", uri=True)) as reader:
        reader.row_factory = ledger_read.sqlite3.Row
        return [dict(row) for row in reader.execute(sql, parameters)]


def _cut_off_call(intent, project="alpha", model=MODEL):
    """Record a cut-off reply through the product's own recorder and return its unfinished calls row."""
    with _work_of(intent, project):
        realtime_spend_recorder._record_rt(model, {}, INPUT_TOKENS, OPENING_OUTPUT_TOKENS, partial_usage=True,
                                           provider=PROVIDER, cache_read_tok=0, cache_write_tok=0)
    row = _rows("SELECT * FROM calls WHERE intent=? ORDER BY rowid DESC LIMIT 1", (intent,))[0]
    assert (row["settlement_complete"], row["cost"]) == (0, None)
    return row


def _finished_call(intent, project="alpha"):
    with _work_of(intent, project):
        realtime_spend_recorder._record_rt(MODEL, {}, INPUT_TOKENS, FINAL_OUTPUT_TOKENS, provider=PROVIDER,
                                           cache_read_tok=0, cache_write_tok=0)


def _bound():
    return pricing.realtime_cost(MODEL, INPUT_TOKENS, model_catalog.published_ceiling(MODEL))


def _floor():
    return pricing.realtime_cost(MODEL, INPUT_TOKENS, 0)


def _today():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def _month():
    return _today()[:-2] + "01"


@contextlib.contextmanager
def _ledger_and_caps(backend="sqlite", spend_cap=None, intent_caps=None, process_cap=ROOMY_CAP):
    """Start from an empty ledger, with only the caps this case names."""
    def empty_both_tables():
        calls._calls_db().execute("DELETE FROM calls")
        budget._ledger()._conn.execute("DELETE FROM spend_events")
    run_ledger_write(empty_both_tables, config.db_path())
    intent_caps = intent_caps or {}
    families = {name: cap for name, cap in intent_caps.items() if name.endswith(":*")}
    with (patch.object(realtime_spend_recorder, "_rt_spent", 0.0),
          patch.object(gate, "_rt_budget", return_value=process_cap),
          patch.object(config, "budget_backend", return_value=backend),
          patch.object(config, "class_cap", return_value=None),
          patch.object(config, "monthly_cap", return_value=None),
          patch.object(config, "daily_cap", return_value=spend_cap),
          patch.object(config, "intent_cap", side_effect=intent_caps.get),
          patch.object(config, "matching_intent_family_caps", side_effect=lambda intent: {
              name: cap for name, cap in families.items() if intent.startswith(name[:-1])})):
        yield


def test_a_hundred_unfinished_calls_refuse_nothing_while_caps_have_room():
    for backend in BACKENDS:
        caps = {**dict.fromkeys(INTENTS, ROOMY_CAP), "family:*": ROOMY_CAP}
        with _ledger_and_caps(backend, ROOMY_CAP, caps):
            for index in range(UNFINISHED_CALLS):
                _cut_off_call(INTENTS[index % len(INTENTS)], PROJECTS[index % len(PROJECTS)])
            assert len(calls.list_unfinished_calls()) == UNFINISHED_CALLS
            for intent in ("other-work", *INTENTS):
                refusal = _paid_call_refusal(intent)
                assert refusal is None, (backend, intent, refusal)


def test_a_really_exceeded_cap_refuses_and_names_the_calls():
    for backend in BACKENDS:
        below_the_estimate = _bound() * 1.5
        for scope, options in (("daily", {"spend_cap": below_the_estimate}),
                               ("intent", {"intent_caps": {"family:three": below_the_estimate}}),
                               ("family", {"intent_caps": {"family:*": below_the_estimate}})):
            with _ledger_and_caps(backend, **options):
                assert _paid_call_refusal("family:three") is None
                first = _cut_off_call("family:three")
                early = _paid_call_refusal("family:three")
                assert early is None, (backend, scope, "one estimate fits under this cap", early)
                second = _cut_off_call("family:three")
                refusal = _paid_call_refusal("family:three")
                for call in (first, second):
                    for expected in (call["id"], call["ts"], MODEL, "family:three",
                                     f"spendguard settle-call --call-id {call['id']}"):
                        assert refusal and expected in refusal, (backend, scope, expected, refusal)


def test_every_reader_returns_with_measured_and_estimated_apart():
    with _ledger_and_caps():
        _finished_call("job-one")
        measured = budget.spent_since(_today())
        first, second = _cut_off_call("job-one"), _cut_off_call("job-one")
        estimate = 2 * _bound()

        for total in (budget.spent_since(_today()), budget.spent_since(_month(), project="alpha"),
                      budget.spent_all_time()):
            exposure = ledger_read.unfinished_exposure_of(total)
            assert abs(total - measured - 2 * _floor()) < TOLERANCE, "only the booked input floors are measured"
            assert exposure.count == 2 and abs(total + exposure.estimated_usd - measured - estimate) < TOLERANCE
        assert ledger_read.unfinished_exposure_of(budget.spent_since(_today(), project="beta")).count == 0

        recorded = ledger_read.read_recorded_call_total()
        assert abs(recorded - measured) < TOLERANCE
        fields = mcp_server.capability_ledger_read_operation({"operation": "recorded-call-total"})
        assert (fields["recorded_call_total"], fields["unfinished_count"]) == (recorded, 2)
        assert abs(fields["unfinished_estimated_usd"] - estimate) < TOLERANCE
        json.dumps(fields)

        rows = {row["id"]: row for row in ledger_read.read_recent_calls()}
        assert len(rows) == 3 and ledger_read.read_filtered_ledger_count(table="calls") == 3
        for call in (first, second):
            row = rows[call["id"]]
            assert row["cost"] is None and row["unfinished"] and abs(row["estimated_usd"] - _bound()) < TOLERANCE
            event = ledger_read.read_ledger_event(call["id"], table="calls")
            assert event["cost"] is None and event["estimate_source"] == row["estimate_source"]
        assert sum("unfinished" in row for row in rows.values()) == 2

        summary = ledger_read.read_call_cost_summary()
        assert [(row["n"], round(row["cost"], 6)) for row in summary] == [(1, round(measured, 6))]
        assert ledger_read.unfinished_exposure_of(summary).count == 2

        with patch.object(calls, "call_recording_consent_enabled", return_value=True):
            flow = calls.flow_agg()
        assert (flow["n"], flow["incomplete_count"]) == (1, 2) and abs(flow["cost"] - measured) < TOLERANCE
        assert abs(flow["unfinished_estimated_usd"] - estimate) < TOLERANCE

        assert lane_value.stamp_from_ledger() is not None
        assert guard.decisions_summary() is not None
        assert sum(row["c"] for row in ledger_read.read_recorded_call_intents(1, 10)) == 3


def test_a_streamed_read_reports_the_unfinished_calls_it_left_out():
    with _ledger_and_caps():
        _finished_call("job-one")
        left_out = _cut_off_call("job-one")
        stream = ledger_read.read_calibration_calls("spendguard:%", backtest=True, _stream=True)
        try:
            ledger_read.unfinished_exposure_of(stream)
        except LookupError as not_started:
            assert "not started" in str(not_started)
        else:
            raise AssertionError("a stream that has read nothing must not report that nothing was left out")
        assert len(list(stream)) == 1
        exposure = ledger_read.unfinished_exposure_of(stream)
        assert [call["id"] for call in exposure.calls] == [left_out["id"]]
        assert abs(exposure.estimated_usd - _bound()) < TOLERANCE


def test_closing_a_call_replaces_its_estimate_exactly_once():
    with _ledger_and_caps():
        call, other = _cut_off_call("job-one"), _cut_off_call("job-two")
        counted = budget.spent_since(_today())
        assert abs(counted + ledger_read.unfinished_exposure_of(counted).estimated_usd - 2 * _bound()) < TOLERANCE
        calls.settle_unfinished_call(call["id"], PROVIDER, MODEL, "usage record checked", actor="operator",
                                     input_tokens=INPUT_TOKENS, output_tokens=FINAL_OUTPUT_TOKENS, apply=True)
        final = pricing.realtime_cost(MODEL, INPUT_TOKENS, FINAL_OUTPUT_TOKENS)
        after = budget.spent_since(_today())
        exposure = ledger_read.unfinished_exposure_of(after)
        assert [row["id"] for row in exposure.calls] == [other["id"]]
        assert abs(after - final - _floor()) < TOLERANCE
        assert abs(after + exposure.estimated_usd - final - _bound()) < TOLERANCE
        assert abs(calls.intent_spend("job-one") - final) < TOLERANCE
        assert ledger_read.unfinished_exposure_of(calls.intent_spend("job-one")).count == 0
        assert len(_rows("SELECT id FROM spend_events WHERE intent='job-one'")) == 1
        calls.settle_unfinished_call(other["id"], PROVIDER, MODEL, "no usage record",
                                     actor="automatic:interrupted-stream", apply=True)
        closed = budget.spent_since(_today())
        assert abs(closed - final - _bound()) < TOLERANCE, "closing at the bound must not change what budgets count"
        assert ledger_read.unfinished_exposure_of(closed).count == 0


def test_a_call_the_catalogue_cannot_bound_uses_the_highest_priced_one():
    with _ledger_and_caps():
        with _work_of("job-one", "alpha"):
            for model, in_tok in ((UNLISTED_MODEL, INPUT_TOKENS), (MODEL, None)):
                calls.record_call(PROVIDER, model, "realtime", None, in_tok=in_tok, out_tok=None, intent="job-one")
        listed = {row["model"]: row for row in calls.list_unfinished_calls()}
        unlisted, uncounted = listed[UNLISTED_MODEL], listed[MODEL]
        known = pricing.realtime_cost(MODEL, INPUT_TOKENS, model_catalog.published_ceiling(MODEL))
        assert unlisted["estimated_usd"] >= known - TOLERANCE, unlisted
        assert uncounted["estimated_usd"] >= known - TOLERANCE, uncounted
        for row in (unlisted, uncounted):
            assert row["estimate_source"], "the estimate must say how it was chosen"
        assert unlisted["estimate_source"] != uncounted["estimate_source"]
        assert _paid_call_refusal() is None
        with patch.object(config, "daily_cap", return_value=unlisted["estimated_usd"]):
            refusal = _paid_call_refusal()
        assert refusal and UNLISTED_MODEL in refusal and unlisted["estimate_source"] in refusal, refusal


class _StreamCutAfterFirstUsage(httpx2.SyncByteStream):
    """Send the opening event, which reports input usage, then lose the connection."""

    def __iter__(self):
        opening = {"type": "message_start", "message": {
            "id": "offline", "type": "message", "role": "assistant", "model": MODEL, "content": [],
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": OPENING_OUTPUT_TOKENS}}}
        yield f"event: message_start\ndata: {json.dumps(opening)}\n\n".encode()
        raise httpx2.ReadError("connection lost")


def test_an_interrupted_stream_does_not_refuse_the_next_call():
    for backend in BACKENDS:
        with _ledger_and_caps(backend, ROOMY_CAP):
            client = anthropic.Anthropic(api_key="offline", max_retries=0, http_client=httpx2.Client(
                transport=httpx2.MockTransport(lambda request: httpx2.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=_StreamCutAfterFirstUsage()))))
            try:
                with calls.context(intent="job-one"), client.messages.stream(
                        model=MODEL, max_tokens=FINAL_OUTPUT_TOKENS,
                        messages=[{"role": "user", "content": "hi"}]) as stream:
                    stream.get_final_message()
            except (httpx2.ReadError, anthropic.APIConnectionError):
                pass
            else:
                raise AssertionError("the stand-in transport did not cut the stream")
            call, = _rows("SELECT * FROM calls WHERE settlement_complete=0")
            assert call["cost"] is None
            assert _paid_call_refusal() is None
            assert _paid_call_refusal("job-one") is None
            listed, = calls.list_unfinished_calls()
            assert abs(listed["estimated_usd"] - _bound()) < TOLERANCE and listed["estimate_source"]


def test_an_estimate_never_enters_a_measured_total():
    with _ledger_and_caps():
        _finished_call("job-one")
        measured = budget.spent_since(_today())
        aggregate = ledger_read.read_spend_aggregates(since=_today())
        _cut_off_call("job-one")
        most_measured = measured + _floor() + TOLERANCE

        tally = receipt_tally.tally(project="alpha")
        for window in ("today", "week", "month"):
            assert tally["api"][window] is not None and tally["api"][window] <= most_measured, (window, tally["api"])
        gap, = [gap for gap in tally["gaps"] if "INCOMPLETE SETTLEMENT" in gap]
        assert "an estimate, not in the measured totals" in gap, gap
        after = ledger_read.read_spend_aggregates(since=_today())
        billed = [sum(float(row["realtime_usd"] or 0) for row in rows) for rows in (aggregate, after)]
        assert billed[1] <= billed[0] + _floor() + TOLERANCE
        assert ledger_read.read_recorded_call_total() <= measured + TOLERANCE
        assert calls.intent_spend("job-one") <= measured + TOLERANCE

        with patch.object(config, "daily_cap", return_value=most_measured):
            assert budget.exceeded(0.0), "the budget counts the estimate"
        assert budget.spent_since(_today()) <= most_measured, "the measured total does not"


def test_a_family_report_states_the_estimate_beside_the_measured_spend():
    family = {"family:*": ROOMY_CAP}
    with _ledger_and_caps(intent_caps=family):
        _cut_off_call("family:three")
        with patch.object(intent_family_visibility.config, "reclaim_config_value", side_effect=lambda section, key, default=None: (
                family if key == "intent_caps" else default)):
            status, = intent_family_visibility.intent_family_budget_statuses()
            report = "\n".join(intent_family_visibility.intent_family_budget_lines())
    assert (status["spent"], status["unfinished_count"], status["state"]) == (0, 1, "OK")
    assert abs(status["unfinished_estimated_usd"] - _bound()) < TOLERANCE
    assert "estimated for 1 unfinished call(s)" in report, report


def test_the_process_budget_counts_measured_spend_only():
    """The estimate stays out of the per-process limit; the input a provider reported stays in it."""
    for backend in BACKENDS:
        with _ledger_and_caps(backend, process_cap=_bound() / 2):
            _cut_off_call("job-one")
            _cut_off_call("job-one")
            assert abs(realtime_spend_recorder.realtime_spend_total() - 2 * _floor()) < TOLERANCE
            refusal = _paid_call_refusal()
            assert refusal is None, (backend, "an estimate used up the process budget", refusal)
            with patch.object(config, "daily_cap", return_value=_bound() * 1.5):
                refusal = _paid_call_refusal()
            assert refusal and "total-daily" in refusal, (backend, "the ledger budget still counts it", refusal)
        with _ledger_and_caps(backend, process_cap=_floor() * 1.5):
            _cut_off_call("job-one")
            assert _paid_call_refusal() is None, "one reported input fits under this budget"
            _cut_off_call("job-one")
            refusal = _paid_call_refusal()
            assert refusal and "GATE_RT_BUDGET" in refusal, (backend, "measured spend must still refuse", refusal)


if __name__ == "__main__":
    gate.install(register_interpreter=False)
    test_a_hundred_unfinished_calls_refuse_nothing_while_caps_have_room()
    test_a_really_exceeded_cap_refuses_and_names_the_calls()
    test_every_reader_returns_with_measured_and_estimated_apart()
    test_a_streamed_read_reports_the_unfinished_calls_it_left_out()
    test_closing_a_call_replaces_its_estimate_exactly_once()
    test_a_call_the_catalogue_cannot_bound_uses_the_highest_priced_one()
    test_an_interrupted_stream_does_not_refuse_the_next_call()
    test_an_estimate_never_enters_a_measured_total()
    test_a_family_report_states_the_estimate_beside_the_measured_spend()
    test_the_process_budget_counts_measured_spend_only()
    print("an unfinished call is counted as an estimate and stops nothing else")
