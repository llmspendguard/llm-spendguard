"""One supported operation closes one unfinished call, once, in both ledgers (offline, temporary ledger)."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-settle-unfinished-call-")

import argparse
import inspect
import io
import json
import os
import re
import subprocess
import sys
import tokenize
from contextlib import ExitStack, closing
from decimal import Decimal
from functools import partial
from unittest.mock import patch

import httpx
import openai

import spendguard
from spendguard.interface import mcp_server
from spendguard.generate.spend_capture import realtime_spend_recorder
from spendguard.interface.capability_cli_callable_generation import registered_callable_cli_commands
from spendguard.interface.capability_cli_help_generation import build_capability_cli_help_root
from spendguard.interface.capability_registry import CAPABILITIES
from spendguard.manage.admission import budget, gate
from spendguard.store.call_corpus import calls
from spendguard.store.configuration import config
from spendguard.store.money_ledger.ledger_writer import run_ledger_write
from spendguard.store.reference_data import model_catalog, pricing
from spendguard.store.reference_data.money_scale import nano_usd_to_usd
from spendguard.store.spend_search import ledger_read

PROVIDER, MODEL = "anthropic", "claude-opus-4-8"
PAID_MODEL = "gpt-5-nano"
INPUT_TOKENS, OPENING_OUTPUT_TOKENS, FINAL_OUTPUT_TOKENS, CACHE_READ_TOKENS = 5000, 2, 900, 1000
REASON = "stream was cut off; usage checked by hand"
OPERATOR = "ledger-operator"
SETTLE_COMMAND, LIST_COMMAND = "settle-call", "unfinished-calls"
AUDIT_PASS = "settle_call"
CLOSED_PERIOD = "2020-01"
PROVIDER_REQUESTS = []


def _answer_paid_request(request):
    PROVIDER_REQUESTS.append(request.url.path)
    return httpx.Response(200, json={
        "id": "offline", "object": "chat.completion", "created": 1, "model": PAID_MODEL,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})


def _attempt_paid_call():
    """Send one gated SDK call to an offline transport; return the refusal text, or None when it was sent."""
    before = len(PROVIDER_REQUESTS)
    client = openai.OpenAI(api_key="offline", max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(_answer_paid_request)))
    try:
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


def _whole_ledger():
    return {table: _rows(f"SELECT * FROM {table} ORDER BY rowid")
            for table in ("calls", "spend_events", "spend_audit")}


def _cut_off_call(intent):
    """Record a cut-off reply through the product's own recorder and return its unfinished calls row."""
    with calls.context(intent=intent):
        realtime_spend_recorder._record_rt(MODEL, {}, INPUT_TOKENS, OPENING_OUTPUT_TOKENS,
                                           partial_usage=True, provider=PROVIDER,
                                           cache_read_tok=0, cache_write_tok=0)
    row = _rows("SELECT * FROM calls WHERE intent=? ORDER BY rowid DESC LIMIT 1", (intent,))[0]
    assert (row["settlement_complete"], row["cost"]) == (0, None)
    assert row["input_cost_floor_nano"] > 0
    return row


def _counted_today(backend):
    """What the daily cap already holds: the money ledger, or this process's own spend without one."""
    return (budget.spent_today() if backend == "sqlite" else realtime_spend_recorder.realtime_spend_total())


def _settle(call, **options):
    arguments = {"call_id": call["id"], "provider": PROVIDER, "model": MODEL, "reason": REASON, "actor": OPERATOR}
    return calls.settle_unfinished_call(**{**arguments, **options})


def _upper_bound(call):
    return float(nano_usd_to_usd(call["input_cost_floor_nano"] * 3))


def _money_rows(intent):
    return _rows("SELECT * FROM spend_events WHERE intent=? ORDER BY rowid", (intent,))


def _booked_nano(intent):
    return sum(row["realtime_usd_nano"] for row in _money_rows(intent))


def _assert_refused(expected, action):
    before = _whole_ledger()
    try:
        action()
    except (ValueError, KeyError) as refusal:
        assert expected in str(refusal), str(refusal)
    else:
        raise AssertionError(f"not refused: {expected}")
    assert _whole_ledger() == before, "a refusal changed the ledger"


def test_an_exceeded_cap_names_the_command_and_closing_the_call_admits_work():
    """The cap sits between the closed amount and the open call's estimate, so only the unfinished call exceeds it."""
    for backend in ("sqlite", "memory"):
        with ExitStack() as stack:
            stack.enter_context(patch.object(config, "budget_backend", return_value=backend))
            for source in ("measured", "bound"):
                stack.enter_context(patch.object(config, "daily_cap", return_value=None))
                assert _attempt_paid_call() is None
                intent = f"settle-gate-{backend}-{source}"
                counted_before = _counted_today(backend)
                call = _cut_off_call(intent)
                assert _attempt_paid_call() is None, "an unfinished call stopped work while the cap had room"
                closing = (pricing.realtime_cost(MODEL, INPUT_TOKENS, FINAL_OUTPUT_TOKENS)
                           if source == "measured" else _upper_bound(call))
                estimate = float(calls.conservative_call_upper_bound(call)["upper_bound_usd"])
                assert closing < estimate
                stack.enter_context(patch.object(
                    config, "daily_cap", return_value=counted_before + (closing + estimate) / 2))
                refusal = _attempt_paid_call()
                for expected in (call["id"], call["ts"], PROVIDER, MODEL, intent,
                                 f"spendguard {SETTLE_COMMAND} --call-id {call['id']}"):
                    assert refusal and expected in refusal, (expected, refusal)
                assert [row["id"] for row in calls.list_unfinished_calls()] == [call["id"]]
                options = ({"input_tokens": INPUT_TOKENS, "output_tokens": FINAL_OUTPUT_TOKENS}
                           if source == "measured" else {"upper_bound_usd": _upper_bound(call)})
                assert _settle(call, **options)["applied"] is False
                assert _attempt_paid_call(), "a dry run opened the gate"
                closed = _settle(call, apply=True, **options)
                assert closed["applied"] and closed["gate_after"]["unfinished_calls_remaining"] == 0
                assert calls.list_unfinished_calls() == []
                assert _attempt_paid_call() is None


def test_dry_run_changes_nothing_and_reports_the_change():
    call = _cut_off_call("settle-dry-run")
    before = _whole_ledger()
    bound = _upper_bound(call)
    with patch("spendguard.store.money_ledger.ledger_writer.run_ledger_write", side_effect=AssertionError("dry run used the writer")):
        plan = _settle(call, upper_bound_usd=bound)
    assert _whole_ledger() == before
    assert Decimal(plan["final_amount_usd"]) == Decimal(str(bound))
    assert Decimal(plan["input_cost_floor_usd"]) == nano_usd_to_usd(call["input_cost_floor_nano"])
    assert plan["calls"]["settlement_complete"] == {"before": 0, "after": 1}
    assert plan["spend_events"]["method"] == "update"
    assert Decimal(plan["spend_events"]["changes"]["realtime_usd"]["after"]) == Decimal(str(bound))
    assert Decimal(plan["spend_events"]["total_change_usd"]) == nano_usd_to_usd(call["input_cost_floor_nano"] * 2)
    assert plan["gate_after"]["unfinished_calls_remaining"] == 0
    applied = _settle(call, upper_bound_usd=bound, apply=True)
    assert {key: applied[key] for key in plan if key != "applied"} == {
        key: plan[key] for key in plan if key != "applied"}, "apply did something the dry run did not show"


def test_measured_close_is_priced_by_the_catalogue_and_counted_once():
    intent = "settle-measured"
    call = _cut_off_call(intent)
    _settle(call, input_tokens=INPUT_TOKENS, output_tokens=FINAL_OUTPUT_TOKENS, apply=True)
    expected = pricing.realtime_cost(MODEL, INPUT_TOKENS, FINAL_OUTPUT_TOKENS, 0)
    row = _rows("SELECT * FROM calls WHERE id=?", (call["id"],))[0]
    assert abs(row["cost"] - expected) < 1 / 10 ** 9
    assert (row["settlement_complete"], row["token_usage_complete"], row["cost_basis"]) == (1, 1, "billed")
    assert (row["in_tok"], row["out_tok"], row["cost_upper_bound_nano"]) == (INPUT_TOKENS, FINAL_OUTPUT_TOKENS, None)
    money, = _money_rows(intent)
    assert money["realtime_usd_nano"] == row["cost_nano"] == _booked_nano(intent)
    assert (money["cost_basis"], money["call_id"], money["out_tok"]) == ("billed", call["id"], FINAL_OUTPUT_TOKENS)


def test_measured_cache_reads_are_priced_as_cache_reads():
    intent = "settle-measured-cache"
    call = _cut_off_call(intent)
    inclusive = INPUT_TOKENS + CACHE_READ_TOKENS
    _settle(call, input_tokens=inclusive, output_tokens=FINAL_OUTPUT_TOKENS,
            cache_read_tokens=CACHE_READ_TOKENS, apply=True)
    row = _rows("SELECT * FROM calls WHERE id=?", (call["id"],))[0]
    expected = pricing.realtime_cost(MODEL, inclusive, FINAL_OUTPUT_TOKENS, CACHE_READ_TOKENS)
    assert abs(row["cost"] - expected) < 1 / 10 ** 9
    money, = _money_rows(intent)
    assert (row["in_tok"], money["in_tok"], money["cache_read_tok"]) == (inclusive, INPUT_TOKENS, CACHE_READ_TOKENS)


def test_upper_bound_stays_an_estimate_and_counts_against_caps():
    intent = "settle-bound"
    call = _cut_off_call(intent)
    bound = _upper_bound(call)
    _settle(call, upper_bound_usd=bound, apply=True)
    row = _rows("SELECT * FROM calls WHERE id=?", (call["id"],))[0]
    bound_nano = call["input_cost_floor_nano"] * 3
    assert (row["cost"], row["cost_nano"]) == (None, None), "an upper bound was stored as measured cost"
    assert (row["cost_upper_bound_nano"], row["cost_basis"], row["settlement_complete"]) == (bound_nano, "estimate", 1)
    assert (row["out_tok"], row["token_usage_complete"]) == (call["out_tok"], call["token_usage_complete"])
    money, = _money_rows(intent)
    assert (money["realtime_usd_nano"], money["cost_basis"], money["call_id"]) == (bound_nano, "estimate", call["id"])
    assert _booked_nano(intent) == bound_nano, "the floor was counted twice"
    assert abs(calls.intent_spend(intent) - bound) < 1 / 10 ** 9


def test_conservative_upper_bound_closes_a_call_without_an_operator():
    """The derived bound is all input plus the model's published output ceiling, and code can apply it."""
    intent = "settle-derived-bound"
    call = _cut_off_call(intent)
    ceiling = model_catalog.published_ceiling(MODEL)
    derived = calls.conservative_call_upper_bound(call)
    expected = pricing.realtime_cost(MODEL, INPUT_TOKENS, ceiling)
    assert abs(float(derived["upper_bound_usd"]) - expected) < 1 / 10 ** 9
    assert derived["max_output_tokens"] == ceiling and MODEL in derived["max_output_source"]
    discounted = {**call, "input_cost_floor_nano": call["input_cost_floor_nano"] // 2, "cache_read_tok": None}
    assert calls.conservative_call_upper_bound(discounted) == derived, "a discounted floor lowered the bound"
    for unknown in ({**call, "in_tok": None}, {**call, "model": "no-such-model"}):
        _assert_refused("state an upper bound explicitly", partial(calls.conservative_call_upper_bound, unknown))
    closed = _settle(call, actor="automatic:interrupted-stream", apply=True)
    assert closed["final_amount_usd"] == derived["upper_bound_usd"]
    assert (closed["cost_basis"], closed["derived_upper_bound"]) == ("estimate", derived)
    entry = _rows("SELECT actor, reason FROM spend_audit ORDER BY id DESC LIMIT 1")[0]
    assert entry["actor"] == "automatic:interrupted-stream"
    assert REASON in entry["reason"] and str(ceiling) in entry["reason"]


def test_amount_below_the_floor_is_refused():
    call = _cut_off_call("settle-below-floor")
    floor = nano_usd_to_usd(call["input_cost_floor_nano"])
    _assert_refused(str(floor), lambda: _settle(call, upper_bound_usd=float(floor / 2), apply=True))
    # All input billed as cache reads prices below a floor computed at the fresh-input rate.
    _assert_refused("below the recorded input-cost floor", lambda: _settle(
        call, input_tokens=INPUT_TOKENS, output_tokens=OPENING_OUTPUT_TOKENS,
        cache_read_tokens=INPUT_TOKENS, apply=True))
    _assert_refused("already recorded", lambda: _settle(
        call, input_tokens=INPUT_TOKENS - 1, output_tokens=FINAL_OUTPUT_TOKENS, apply=True))
    _settle(call, upper_bound_usd=float(floor), apply=True)
    assert _booked_nano("settle-below-floor") == call["input_cost_floor_nano"]


def test_wrong_or_closed_rows_and_unclear_sources_are_refused():
    call = _cut_off_call("settle-refusals")
    bound = _upper_bound(call)
    _assert_refused("no call", lambda: _settle(call, call_id="not-a-call", upper_bound_usd=bound, apply=True))
    _assert_refused("provider", lambda: _settle(call, provider="openai", upper_bound_usd=bound, apply=True))
    _assert_refused("model", lambda: _settle(call, model=PAID_MODEL, upper_bound_usd=bound, apply=True))
    for blank in ("", "  "):
        _assert_refused("reason", partial(_settle, call, reason=blank, upper_bound_usd=bound, apply=True))
    _assert_refused("either", lambda: _settle(call, upper_bound_usd=bound, input_tokens=INPUT_TOKENS,
                                              output_tokens=FINAL_OUTPUT_TOKENS, apply=True))
    _assert_refused("both", lambda: _settle(call, input_tokens=INPUT_TOKENS, apply=True))
    for unusable in (float("nan"), float("inf"), -bound, 0):
        _assert_refused("positive amount", partial(_settle, call, upper_bound_usd=unusable, apply=True))
    batch_id = calls.record_call(PROVIDER, MODEL, "batch", None, in_tok=INPUT_TOKENS, out_tok=None,
                                 intent="settle-batch")
    batch = _rows("SELECT * FROM calls WHERE id=?", (batch_id,))[0]
    assert batch["settlement_complete"] == 0
    _assert_refused("batch", lambda: _settle(batch, upper_bound_usd=bound, apply=True))
    assert budget_refusal_mentions(batch_id)
    calls.reconcile_calls_batch_estimate(PROVIDER, MODEL, "settle-batch", INPUT_TOKENS, FINAL_OUTPUT_TOKENS, bound)
    _settle(call, upper_bound_usd=bound, apply=True)
    _assert_refused("not unfinished", lambda: _settle(call, upper_bound_usd=bound, apply=True))
    _assert_refused("not unfinished", lambda: _settle(call, upper_bound_usd=bound))


def budget_refusal_mentions(call_id):
    """A batch row is named in the refusal without being offered this command."""
    unfinished = ledger_read.unfinished_exposure_of(budget.spent_today())
    refusal = unfinished.matching(lambda call: call["id"] == call_id).refusal_detail()
    lines = [line for line in refusal.splitlines() if call_id in line]
    return bool(lines) and all(f"--call-id {call_id}" not in line for line in lines)


def test_twin_calls_close_one_at_a_time_and_mismatches_are_refused():
    intent = "settle-twins"
    first, second = _cut_off_call(intent), _cut_off_call(intent)
    assert first["id"] != second["id"]
    bound = _upper_bound(first)
    _settle(second, upper_bound_usd=bound, apply=True)
    assert [row["call_id"] or None for row in _money_rows(intent)] == [None, second["id"]]
    assert _booked_nano(intent) == first["input_cost_floor_nano"] * 4
    with patch.object(config, "budget_backend", return_value="memory"):
        unbooked = _cut_off_call(intent)
    _assert_refused("cannot be matched", lambda: _settle(first, upper_bound_usd=bound, apply=True))
    run_ledger_write(lambda: calls._calls_db().execute("DELETE FROM calls WHERE id=?", (unbooked["id"],)))
    _settle(first, upper_bound_usd=bound, apply=True)
    assert _booked_nano(intent) == first["input_cost_floor_nano"] * 6


def _move_to_closed_period(intent):
    """Place an intent's money rows in an earlier month and close that month, as a month-end close would."""
    def close_earlier_month():
        ledger = budget._ledger()
        ledger._conn.execute("UPDATE spend_events SET period=? WHERE intent=?", (CLOSED_PERIOD, intent))
        ledger.lock_period(CLOSED_PERIOD, reason="month end", actor=OPERATOR)
    run_ledger_write(close_earlier_month)


def test_locked_period_gets_a_linked_correction():
    intent = "settle-locked"
    call, twin = _cut_off_call(intent), _cut_off_call(intent)
    _move_to_closed_period(intent)
    originals = _money_rows(intent)
    bound = _upper_bound(call)
    for closing_call in (call, twin):
        assert _settle(closing_call, upper_bound_usd=bound, apply=True)["spend_events"]["method"] == "adjust"
    rows = _money_rows(intent)
    assert rows[:len(originals)] == originals, "a closed-month row was edited"
    corrections = rows[len(originals):]
    assert [(row["adjusts_id"], row["call_id"]) for row in corrections] == [
        (originals[0]["id"], call["id"]), (originals[1]["id"], twin["id"])], [
            {key: row[key] for key in ("id", "adjusts_id", "call_id", "status", "realtime_usd")} for row in rows]
    assert _booked_nano(intent) == call["input_cost_floor_nano"] * 6
    assert all((row["num_calls"], row["in_tok"] or 0) == (0, 0) for row in corrections), "a call was counted again"


def test_call_without_a_booked_floor_is_booked_once():
    """With no recorded floor there is no money row yet: the money ledger gains one, or stays unused."""
    for backend, expected_rows in (("sqlite", 1), ("memory", 0)):
        intent = f"settle-no-floor-{backend}"
        with patch.object(config, "budget_backend", return_value=backend):
            with patch.object(pricing, "input_cost_lower_bound", side_effect=KeyError("no price")), \
                    calls.context(intent=intent):
                realtime_spend_recorder._record_rt(MODEL, {}, INPUT_TOKENS, None, partial_usage=True, provider=PROVIDER)
            call = _rows("SELECT * FROM calls WHERE intent=?", (intent,))[0]
            assert (call["input_cost_floor_nano"], _money_rows(intent)) == (None, [])
            _settle(call, input_tokens=INPUT_TOKENS, output_tokens=FINAL_OUTPUT_TOKENS, apply=True)
        closed = _rows("SELECT * FROM calls WHERE id=?", (call["id"],))[0]
        assert [(row["realtime_usd_nano"], row["call_id"], row["occurred_at"]) for row in _money_rows(intent)] == [
            (closed["cost_nano"], call["id"], call["ts"])] * expected_rows


def test_audit_record_and_chain():
    intent = "settle-audit"
    call = _cut_off_call(intent)
    before = _rows("SELECT COALESCE(MAX(id),0) AS last FROM spend_audit")[0]["last"]
    _settle(call, upper_bound_usd=_upper_bound(call), apply=True)
    entries = _rows("SELECT * FROM spend_audit WHERE id>? ORDER BY id", (before,))
    assert entries and all(entry["pass"] == AUDIT_PASS and entry["actor"] == OPERATOR and entry["ts"]
                           and entry["reason"] == f"upper_bound: {REASON}" for entry in entries), entries
    settlement, = [entry for entry in entries if entry["field"] == f"calls:{call['id']}"]
    assert json.loads(settlement["old_value"])["settlement_complete"] == 0
    assert json.loads(settlement["new_value"])["settlement_complete"] == 1
    assert "realtime_usd" in {entry["field"] for entry in entries}
    assert budget._ledger().verify_audit_chain()[0]


def test_failure_between_the_two_writes_leaves_both_ledgers_unchanged():
    call = _cut_off_call("settle-crash")
    before = _whole_ledger()
    book_money = calls._apply_money_settlement
    ledger_type = type(budget._ledger())

    def fail_after_money(*arguments):
        book_money(*arguments)
        raise OSError("injected failure between the two writes")

    for target in (patch.object(calls, "_apply_money_settlement", fail_after_money),
                   patch.object(ledger_type, "audit", side_effect=OSError("injected failure after both writes"))):
        with target:
            try:
                _settle(call, upper_bound_usd=_upper_bound(call), apply=True)
            except OSError as failure:
                assert "injected" in str(failure)
            else:
                raise AssertionError("the injected failure did not surface")
        assert _whole_ledger() == before
    _settle(call, upper_bound_usd=_upper_bound(call), apply=True)


def test_capability_is_declared_once_for_every_surface():
    generated = registered_callable_cli_commands()
    parsers = next(action.choices for action in build_capability_cli_help_root()._actions
                   if isinstance(action, argparse._SubParsersAction))
    for command, function in ((SETTLE_COMMAND, calls.settle_unfinished_call),
                              (LIST_COMMAND, calls.list_unfinished_calls)):
        capability, variant = generated[command]
        assert sum(item.id == capability.id for item in CAPABILITIES) == 1
        assert spendguard.CAPABILITY_API_COVERAGE.get(capability.id)
        assert mcp_server.CAPABILITY_MCP_COVERAGE.get(capability.id)
        signature = inspect.signature(function).parameters
        assert [parameter.name for parameter in variant.parameters] == list(signature)
        help_text = parsers[command].format_help()
        for parameter in variant.parameters:
            assert parameter.help.strip() and "--" + parameter.name.replace("_", "-") in help_text
            assert parameter.required == (signature[parameter.name].default is inspect.Parameter.empty)


def test_generated_command_dry_runs_then_applies():
    from contextlib import redirect_stdout
    from spendguard.interface import cli
    call = _cut_off_call("settle-cli")
    command = [SETTLE_COMMAND, "--call-id", call["id"], "--provider", PROVIDER, "--model", MODEL,
               "--upper-bound-usd", str(_upper_bound(call)), "--reason", REASON]
    before = _whole_ledger()
    for arguments, unfinished in ((command, 1), ([*command, "--apply"], 0)):
        output = io.StringIO()
        with redirect_stdout(output):
            assert not cli._dispatch(arguments)
        assert call["id"] in output.getvalue() and "final_amount_usd" in output.getvalue()
        assert len(calls.list_unfinished_calls()) == unfinished
        assert (_whole_ledger() == before) is bool(unfinished)


def test_ledger_written_by_an_earlier_release_is_closed():
    """An existing ledger lacks the settlement columns: the dry run copes, and apply adds them."""
    call = _cut_off_call("settle-earlier-release")
    settlement_columns = {"cost_basis", calls.CALL_UPPER_BOUND_NANO_COLUMN}

    def drop_settlement_columns():
        for column in settlement_columns:
            calls._calls_db().execute(f"ALTER TABLE calls DROP COLUMN {column}")

    run_ledger_write(drop_settlement_columns)
    assert not settlement_columns & set(_rows("SELECT * FROM calls LIMIT 1")[0])
    command = [sys.executable, "-m", "spendguard", SETTLE_COMMAND, "--call-id", call["id"], "--provider", PROVIDER,
               "--model", MODEL, "--reason", REASON]
    before = _whole_ledger()
    dry_run = subprocess.run(command, capture_output=True, text=True, env=os.environ.copy(), check=False)
    assert dry_run.returncode == 0 and '"applied": false' in dry_run.stdout, dry_run.stdout + dry_run.stderr
    assert _whole_ledger() == before
    applied = subprocess.run([*command, "--apply"], capture_output=True, text=True, env=os.environ.copy(), check=False)
    assert applied.returncode == 0 and '"applied": true' in applied.stdout, applied.stdout + applied.stderr
    row = _rows("SELECT * FROM calls WHERE id=?", (call["id"],))[0]
    assert (row["settlement_complete"], row["cost_basis"]) == (1, "estimate")
    assert _booked_nano("settle-earlier-release") == row[calls.CALL_UPPER_BOUND_NANO_COLUMN]


def test_operation_holds_no_price_literal():
    for function in (calls.settle_unfinished_call, calls._final_settlement_nano, calls._plan_call_settlement,
                     calls._plan_money_settlement, calls._apply_money_settlement):
        source = inspect.getsource(function)
        numbers = {token.string for token in tokenize.generate_tokens(io.StringIO(source).readline)
                   if token.type == tokenize.NUMBER}
        assert numbers <= {"0", "1", "10"}, (function.__name__, numbers)
    assert re.search(r"pricing\.price\(", inspect.getsource(calls._final_settlement_nano))


if __name__ == "__main__":
    config.save_config(lambda settings: settings.setdefault("budget", {}).update(backend="sqlite"),
                       reason="offline settlement test")
    gate.install(register_interpreter=False)
    test_an_exceeded_cap_names_the_command_and_closing_the_call_admits_work()
    test_dry_run_changes_nothing_and_reports_the_change()
    test_measured_close_is_priced_by_the_catalogue_and_counted_once()
    test_measured_cache_reads_are_priced_as_cache_reads()
    test_upper_bound_stays_an_estimate_and_counts_against_caps()
    test_conservative_upper_bound_closes_a_call_without_an_operator()
    test_amount_below_the_floor_is_refused()
    test_wrong_or_closed_rows_and_unclear_sources_are_refused()
    test_twin_calls_close_one_at_a_time_and_mismatches_are_refused()
    test_locked_period_gets_a_linked_correction()
    test_call_without_a_booked_floor_is_booked_once()
    test_audit_record_and_chain()
    test_failure_between_the_two_writes_leaves_both_ledgers_unchanged()
    test_capability_is_declared_once_for_every_surface()
    test_generated_command_dry_runs_then_applies()
    test_ledger_written_by_an_earlier_release_is_closed()
    test_operation_holds_no_price_literal()
    print("one unfinished call is closed once in both ledgers")
