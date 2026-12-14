"""A new intent can be budgeted before the calls ledger has been initialized."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-intent-budget-read-on-uninitialised-ledger-")
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
from contextlib import nullcontext
from unittest import mock

PROVIDER = "openai"
MODEL = "gpt-5-nano"
INTENT = "fresh-intent-budget-proof"
PROMPT = "budget proof"
DECLARED_OUTPUT_TOKENS = 100000
INPUT_TOKENS = 3
CAP_MULTIPLIER_ABOVE = 2
CAP_MULTIPLIER_BELOW = 0.5
FAKE_FILE_ID = "file-stub"
FAKE_BATCH_ID = "batch-stub"
ANTHROPIC_MODEL = "claude-haiku-4-5"
ANTHROPIC_OUTPUT_TOKENS = 1000
STUB_REPLY = "stub reply"
DEADLINE_SCAN_ROWS = 512
DEADLINE_VIRTUAL_ADVANCE_S = 60


def run_fresh_intent_budget_case(admit, damaged=False, partial=False, deadline=False, booked=False, marker=False):
    import spendguard
    spendguard.require()
    from spendguard import calls, config, models, pricing, submit
    from spendguard.manage.admission import gate
    from spendguard.store.call_corpus import call_corpus_accessors

    deadline_context = nullcontext()
    if deadline:
        from contextlib import ExitStack
        from spendguard import budget, ledger, ledger_read
        from spendguard.store.configuration import ledger_connection
        calls.record_call("openai", MODEL, "realtime", 0, intent=INTENT)
        state = threading.local()
        clock = types.SimpleNamespace(**{name: getattr(time, name) for name in dir(time)})
        clock.monotonic = lambda: time.monotonic() + getattr(state, "elapsed", 0)
        original_check = call_corpus_accessors.check_family_intent_settlements

        def expire_on_real_intent_scan(connection, *args, **kwargs):
            def charge_intent_scan(value):
                state.elapsed = DEADLINE_VIRTUAL_ADVANCE_S
                return value

            connection.create_function("charge_intent_scan", 1, charge_intent_scan)
            connection.execute("WITH RECURSIVE rows(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM rows WHERE n<?) "
                               "SELECT sum(charge_intent_scan(n)) FROM rows", (DEADLINE_SCAN_ROWS,)).fetchone()
            return original_check(connection, *args, **kwargs)

        deadline_context = ExitStack()
        for module in (ledger, ledger_read, ledger_connection, budget):
            deadline_context.enter_context(mock.patch.object(module, "time", clock))
        deadline_context.enter_context(mock.patch.object(call_corpus_accessors, "check_family_intent_settlements",
                                                        side_effect=expire_on_real_intent_scan))

    if damaged:
        calls.record_call("openai", MODEL, "realtime", 0, intent=INTENT)
        with sqlite3.connect(config.db_path()) as connection:
            connection.execute("DROP TABLE calls")
    if partial:
        from spendguard.store.money_ledger import ledger_schema_migrations
        with sqlite3.connect(config.db_path()) as connection:
            ledger_schema_migrations.nano_schema_migration_completed(
                connection, ledger_schema_migrations.CALL_NANO_SCHEMA_MIGRATION)
            ledger_schema_migrations.record_nano_schema_migration_completion(
                connection, ledger_schema_migrations.CALL_NANO_SCHEMA_MIGRATION)

    if booked:
        book_unrecorded_batch_charge()

    seen = []
    provider_calls = []
    original_read = call_corpus_accessors.resolve_calls_intent_spend

    def observe_fresh_intent_read(*args, **kwargs):
        try:
            return original_read(*args, **kwargs)
        finally:
            seen.append(True)

    def stub_file_upload(_self, **kwargs):
        provider_calls.append("upload")
        return types.SimpleNamespace(id=FAKE_FILE_ID)

    def stub_batch_create(_self, **kwargs):
        provider_calls.append("batch")
        return types.SimpleNamespace(id=FAKE_BATCH_ID)

    class StubFiles:
        create = gate._wrap_gated(stub_file_upload, False, pre=lambda _self, args, kw: gate._gate_openai_files(kw, args))

    class StubBatches:
        create = stub_batch_create

    class StubClient:
        def __init__(self, **kwargs):
            self.files = StubFiles()
            self.batches = StubBatches()

    basis = pricing.batch_cost(MODEL, INPUT_TOKENS, DECLARED_OUTPUT_TOKENS, provider="openai")
    cap = basis * (CAP_MULTIPLIER_ABOVE if admit else CAP_MULTIPLIER_BELOW)
    with deadline_context, mock.patch.dict(sys.modules, {"openai": types.SimpleNamespace(OpenAI=StubClient), "tiktoken": None}), \
            mock.patch.object(models, "resolve_effort", return_value="minimal"), \
            mock.patch.object(call_corpus_accessors, "resolve_calls_intent_spend", side_effect=observe_fresh_intent_read), \
            config.scoped_intent_cap(INTENT, cap):
        calls.set_context(batch_expected_out=DECLARED_OUTPUT_TOKENS)
        try:
            result = submit.submit_chat_tasks([PROMPT], MODEL, intent=INTENT, preflight=False,
                                              avg_out_tokens=DECLARED_OUTPUT_TOKENS)
        except gate.SpendGateRefused as failure:
            if deadline:
                assert "wall-clock budget" in str(failure), str(failure)
                assert seen and not provider_calls, (seen, provider_calls)
                print(f"deadline refusal: {failure}")
                return
            if marker:
                assert "marker catalogue failure" in str(failure), str(failure)
                assert seen and not provider_calls, (seen, provider_calls)
                return
            if booked:
                assert "prior spend exists in spend_events" in str(failure), str(failure)
                assert "per-intent spend cannot be determined" in str(failure), str(failure)
                assert seen and not provider_calls, (seen, provider_calls)
                return
            if damaged or partial:
                assert "no such table: calls" in str(failure), str(failure)
                assert "OperationalError" in str(failure), str(failure)
                assert "wall-clock" not in str(failure).lower(), str(failure)
                assert seen and not provider_calls, (seen, provider_calls)
                print(f"{sys.argv[1]} refusal: {failure}")
                return
            assert not admit, f"fresh ledger refused: {failure}"
            assert "cap" in str(failure).lower() and f"${cap:.2f}" in str(failure), str(failure)
            assert "ledger read failed" not in str(failure).lower(), str(failure)
            assert seen and not provider_calls, (seen, provider_calls)
        else:
            assert not (damaged or partial or deadline or booked or marker), f"invalid ledger admitted: {result}"
            assert admit, f"below-cap request admitted: {result}"
            assert result["batch_id"] == FAKE_BATCH_ID, result
            assert seen and provider_calls == ["upload", "batch"], (seen, provider_calls)


def prove_fresh_intent_admitted():
    run_fresh_intent_budget_case(True)


def prove_fresh_intent_cap_refusal():
    run_fresh_intent_budget_case(False)


def prove_anthropic_fresh_intent_admitted():
    import spendguard
    spendguard.require()
    from spendguard import config, pricing, submit
    from spendguard.manage.admission import gate
    from spendguard.store.call_corpus import call_corpus_accessors

    seen, provider_calls = [], []
    original_read = call_corpus_accessors.resolve_calls_intent_spend

    def observe_anthropic_intent_read(*args, **kwargs):
        seen.append(True)
        return original_read(*args, **kwargs)

    def stub_anthropic_batch_create(_self, **kwargs):
        provider_calls.append(True)
        return types.SimpleNamespace(id=FAKE_BATCH_ID)

    class StubAnthropicBatches:
        create = gate._wrap_gated(stub_anthropic_batch_create, False,
                                  pre=lambda _self, args, kw: gate._gate_anthropic(kw, args))

    class StubAnthropicClient:
        def __init__(self, **kwargs):
            self.messages = types.SimpleNamespace(batches=StubAnthropicBatches())

    basis = pricing.batch_cost(ANTHROPIC_MODEL, INPUT_TOKENS, ANTHROPIC_OUTPUT_TOKENS, provider="anthropic")
    with mock.patch.dict(sys.modules, {"anthropic": types.SimpleNamespace(Anthropic=StubAnthropicClient)}), \
            mock.patch.object(call_corpus_accessors, "resolve_calls_intent_spend", side_effect=observe_anthropic_intent_read), \
            config.scoped_intent_cap(INTENT, basis * CAP_MULTIPLIER_ABOVE):
        result = submit.submit_message_batch([PROMPT], ANTHROPIC_MODEL, intent=INTENT,
                                             expected_out_tokens=ANTHROPIC_OUTPUT_TOKENS, preflight=False)
    assert result["batch_id"] == FAKE_BATCH_ID, result
    assert result["estimate"]["out_basis"] == "declared", result
    assert seen and provider_calls == [True], (seen, provider_calls)


def prove_realtime_fresh_intent_admitted():
    import spendguard
    spendguard.require()
    from spendguard import adapters, config, pricing
    from spendguard.manage.admission import gate
    from spendguard.store.call_corpus import call_corpus_accessors

    seen, provider_calls = [], []
    original_read = call_corpus_accessors.resolve_calls_intent_spend

    def observe_realtime_intent_read(*args, **kwargs):
        seen.append(True)
        return original_read(*args, **kwargs)

    def stub_realtime_create(_self, **kwargs):
        provider_calls.append(True)
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=STUB_REPLY), finish_reason="stop")],
            usage=types.SimpleNamespace(prompt_tokens=INPUT_TOKENS, completion_tokens=INPUT_TOKENS))

    class StubRealtimeCompletions:
        create = gate._wrap_rt(stub_realtime_create, gate._est_oai_chat, gate._act_oai_chat, False)

    class StubRealtimeClient:
        def __init__(self, **kwargs):
            self.chat = types.SimpleNamespace(completions=StubRealtimeCompletions())

    basis = pricing.realtime_cost(MODEL, INPUT_TOKENS, DECLARED_OUTPUT_TOKENS, provider="openai")
    with mock.patch.dict(sys.modules, {"openai": types.SimpleNamespace(OpenAI=StubRealtimeClient)}), \
            mock.patch.object(config, "api_key", return_value=STUB_REPLY), \
            mock.patch.object(call_corpus_accessors, "resolve_calls_intent_spend", side_effect=observe_realtime_intent_read), \
            config.scoped_intent_cap(INTENT, basis * CAP_MULTIPLIER_ABOVE):
        result = adapters.call(MODEL, PROMPT, intent=INTENT, metered_only=True,
                               no_substitution=True, retries=0, _route=False)
    assert result["text"] == STUB_REPLY and not result["error"], result
    assert seen and provider_calls == [True], (seen, provider_calls)



def book_unrecorded_batch_charge():
    from spendguard import calls, config
    from spendguard.manage.admission import budget
    with mock.patch.dict(os.environ, {"SPENDGUARD_CALLS": "0"}), \
            mock.patch.object(config, "budget_backend", return_value="sqlite"):
        assert not calls.call_recording_consent_enabled()
        # Reproduce a ledger written before metered batch rows were always recorded.
        budget.record_charge(PROVIDER, MODEL, "batch", CAP_MULTIPLIER_ABOVE)
    with sqlite3.connect(config.db_path()) as connection:
        assert connection.execute("SELECT 1 FROM spend_events LIMIT 1").fetchone()
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name='calls'").fetchone()


def prove_booked_charge_refuses():
    run_fresh_intent_budget_case(True, booked=True)


def prove_created_ledger_rechecked():
    from spendguard import calls
    from spendguard.store.spend_search import ledger_read
    original = ledger_read.consumer_calls_schema_is_uninitialised
    created = []
    def create_charge_after_classification(connection, migration):
        result = original(connection, migration)
        if not created:
            subprocess.run([sys.executable, __file__, "book-only"], check=True, env=os.environ.copy())
            created.append(True)
        return result
    with mock.patch.object(ledger_read, "consumer_calls_schema_is_uninitialised", side_effect=create_charge_after_classification):
        try:
            calls.intent_spend(INTENT)
        except Exception as failure:
            assert "prior spend exists in spend_events" in str(failure), str(failure)
        else:
            raise AssertionError("newly created ledger ignored")



def prove_created_calls_schema_is_read():
    from spendguard import calls
    from spendguard.store.spend_search import ledger_read
    original = ledger_read.consumer_calls_schema_is_uninitialised
    def create_call_after_classification(connection, migration):
        result = original(connection, migration)
        subprocess.run([sys.executable, __file__, "record-only"], check=True, env=os.environ.copy())
        return result
    with mock.patch.object(ledger_read, "consumer_calls_schema_is_uninitialised",
                           side_effect=create_call_after_classification):
        assert calls.intent_spend(INTENT) == CAP_MULTIPLIER_ABOVE


def prove_marker_read_failure_refuses():
    from spendguard.store.spend_search import ledger_read
    original = ledger_read.consumer_calls_schema_is_uninitialised
    class MarkerFaultConnection:
        def __init__(self, connection):
            self.connection = connection
        def execute(self, query, *args):
            if "ledger_schema_migrations" in query:
                raise sqlite3.OperationalError("marker catalogue failure")
            return self.connection.execute(query, *args)
    with mock.patch.object(ledger_read, "consumer_calls_schema_is_uninitialised",
                           side_effect=lambda connection, migration: original(MarkerFaultConnection(connection), migration)):
        run_fresh_intent_budget_case(True, marker=True)



def prove_every_unattributed_activity_table_refuses():
    from spendguard.store.spend_search import ledger_read
    for table in ledger_read.CONSUMER_PRIOR_SPEND_TABLES:
        with sqlite3.connect(":memory:") as connection:
            connection.execute(f'CREATE TABLE "{table}" (evidence INTEGER)')
            ledger_read.require_no_unattributed_consumer_spend(connection)
            connection.execute(f'INSERT INTO "{table}" VALUES (1)')
            try:
                ledger_read.require_no_unattributed_consumer_spend(connection)
            except ledger_read.LedgerReadSchemaError as failure:
                assert table in str(failure), str(failure)
            else:
                raise AssertionError(f"activity in {table} was ignored")


def prove_family_doctor_reports_unknown():
    from spendguard.manage.admission import intent_family_visibility
    from contextlib import redirect_stdout
    from io import StringIO
    book_unrecorded_batch_charge()
    caps = {INTENT + ":*": CAP_MULTIPLIER_ABOVE}
    output = StringIO()
    with mock.patch.object(intent_family_visibility.config, "reclaim_config_value",
                              side_effect=lambda _section, key, default: caps if key == "intent_caps" else default), \
            mock.patch.object(intent_family_visibility.config, "matching_intent_family_caps", return_value=caps), \
            redirect_stdout(output):
        intent_family_visibility.print_doctor_intent_family_budgets()
    text = output.getvalue()
    assert "prior spend exists in spend_events" in text, text
    assert "— OK" not in text, text


def main():
    if len(sys.argv) > 1:
        if sys.argv[1] == "record-only":
            from spendguard import calls
            calls.record_call(PROVIDER, MODEL, "realtime", CAP_MULTIPLIER_ABOVE, intent=INTENT)
        elif sys.argv[1] == "book-only":
            book_unrecorded_batch_charge()
        elif sys.argv[1] == "booked":
            prove_booked_charge_refuses()
        elif sys.argv[1] == "race":
            prove_created_ledger_rechecked()
        elif sys.argv[1] == "race-calls":
            prove_created_calls_schema_is_read()
        elif sys.argv[1] == "marker":
            prove_marker_read_failure_refuses()
        elif sys.argv[1] == "doctor":
            prove_family_doctor_reports_unknown()
        elif sys.argv[1] == "tables":
            prove_every_unattributed_activity_table_refuses()
        elif sys.argv[1] == "admit":
            prove_fresh_intent_admitted()
        elif sys.argv[1] == "damaged":
            run_fresh_intent_budget_case(True, damaged=True)
        elif sys.argv[1] == "anthropic":
            prove_anthropic_fresh_intent_admitted()
        elif sys.argv[1] == "partial":
            run_fresh_intent_budget_case(True, partial=True)
        elif sys.argv[1] == "realtime":
            prove_realtime_fresh_intent_admitted()
        elif sys.argv[1] == "deadline":
            run_fresh_intent_budget_case(True, deadline=True)
        else:
            prove_fresh_intent_cap_refusal()
        return
    for mode in ("admit", "refuse", "damaged", "anthropic", "partial", "realtime", "deadline", "booked", "race", "race-calls", "marker", "doctor", "tables"):
        with tempfile.TemporaryDirectory(prefix="intent-budget-proof-") as home:
            env = dict(os.environ, HOME=home, SPENDGUARD_HOME=home, PYTHONUSERBASE=home,
                       XDG_CONFIG_HOME=home, XDG_CACHE_HOME=home)
            subprocess.run([sys.executable, __file__, mode], env=env, check=True)
    print("fresh intent budget proofs passed")


if __name__ == "__main__":
    main()
