"""Projection errors retain their real ledger failure while admission stays closed."""
import datetime
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
from unittest import mock

from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)

from spendguard import budget, calls, config, ledger_read, models, pricing, submit
from spendguard.ledger import SpendLedger
from spendguard.manage.admission import gate

PROVIDER = "openai"
MODEL = "gpt-5-nano"
INTENT = "projection-error-proof"
PROMPT = "budget proof"
JOB = "projection-error-job"
AMOUNT = 1.0
CAP = 10.0
OUTPUT_TOKENS = 100000
INPUT_TOKENS = 3
CAP_MULTIPLIER = 2
SQLITE_COLUMN_ERROR = "no such column"
DEADLINE_TEXT = "wall-clock budget"
INTENT_REFUSAL_TEXT = "Intent budget ledger read failed: Ledger read schema unavailable: OperationalError: no such column: ts"
SLOW_STEPS = 1000000000
TIME_BUDGET = 0.02
SLOW_SQL = ("WITH RECURSIVE work(value) AS (VALUES(0) UNION ALL SELECT value+1 FROM work "
            "WHERE value<?) SELECT SUM(value) FROM work")


def projection_damage_setup():
    ledger = SpendLedger()
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    ledger.record_event({"kind": "realtime", "usd": AMOUNT, "source": JOB, "occurred_at": today, "day": today})
    with sqlite3.connect(config.db_path()) as connection:
        connection.execute("DROP TABLE spend_events")
        connection.execute("CREATE TABLE spend_events (placeholder INTEGER)")
    budget._reset_ledger()
    return today


def assert_projection_schema_failure(read):
    try:
        read()
    except Exception as failure:
        assert type(failure) is ledger_read.LedgerReadSchemaError, f"unexpected {type(failure).__name__}: {failure}"
        assert SQLITE_COLUMN_ERROR in str(failure), str(failure)
        assert not isinstance(failure, ledger_read.LedgerReadTimeout), f"observed {type(failure).__name__}: {failure}"
        assert DEADLINE_TEXT not in str(failure), f"observed {type(failure).__name__}: {failure}"
    else:
        raise AssertionError("damaged schema returned a value")


def spent_since_on_damaged_schema_names_the_schema_error():
    today = projection_damage_setup()
    assert_projection_schema_failure(lambda: budget.spent_since(today))


def spent_all_time_on_damaged_schema_names_the_schema_error():
    projection_damage_setup()
    assert_projection_schema_failure(budget.spent_all_time)


def spent_by_job_on_damaged_schema_names_the_schema_error():
    projection_damage_setup()
    assert_projection_schema_failure(lambda: budget.spent_by_job(JOB))


def meta_spent_since_on_damaged_schema_names_the_schema_error():
    today = projection_damage_setup()
    assert_projection_schema_failure(lambda: budget.meta_spent_since(today))


def intent_cap_refusal_chain_has_no_false_deadline():
    calls.record_call(PROVIDER, MODEL, "realtime", 0, intent=INTENT)
    with sqlite3.connect(config.db_path()) as connection:
        connection.execute("DROP TABLE calls")
        connection.execute("CREATE TABLE calls (intent TEXT)")
    provider_calls = []
    def stub_upload(_self, **kwargs):
        provider_calls.append(True)
    class StubFiles:
        create = gate._wrap_gated(stub_upload, False, pre=lambda _self, args, kw: gate._gate_openai_files(kw, args))
    class StubClient:
        def __init__(self, **kwargs):
            self.files = StubFiles()
            self.batches = types.SimpleNamespace(create=stub_upload)
    basis = pricing.batch_cost(MODEL, INPUT_TOKENS, OUTPUT_TOKENS, provider=PROVIDER)
    with mock.patch.dict(sys.modules, {"openai": types.SimpleNamespace(OpenAI=StubClient), "tiktoken": None}), \
            mock.patch.object(models, "resolve_effort", return_value="minimal"), \
            config.scoped_intent_cap(INTENT, basis * CAP_MULTIPLIER):
        calls.set_context(batch_expected_out=OUTPUT_TOKENS)
        try:
            submit.submit_chat_tasks([PROMPT], MODEL, intent=INTENT, preflight=False, avg_out_tokens=OUTPUT_TOKENS)
        except gate.SpendGateRefused as failure:
            assert str(failure) == INTENT_REFUSAL_TEXT, str(failure)
            assert not provider_calls, f"observed {type(failure).__name__}: {failure}"
            pending, seen = [failure], set()
            while pending:
                current = pending.pop()
                if id(current) in seen:
                    continue
                seen.add(id(current))
                assert not isinstance(current, ledger_read.LedgerQueryDeadline), f"false deadline in chain: {current}"
                pending.extend(item for item in (current.__cause__, current.__context__) if item is not None)
        else:
            raise AssertionError("damaged intent ledger admitted")


def budget_cap_check_still_refuses_on_damaged_schema():
    projection_damage_setup()
    with mock.patch.object(config, "budget_backend", return_value="sqlite"), \
            mock.patch.object(config, "daily_cap", return_value=CAP):
        try:
            gate._budget_check(AMOUNT, MODEL, PROVIDER, "llm")
        except gate.SpendGateRefused:
            return
    raise AssertionError("damaged ledger admitted")


def genuine_timeout_still_reports_query_deadline():
    SpendLedger()
    def slow_projection(reader, *args, **kwargs):
        reader._conn.execute(SLOW_SQL, (SLOW_STEPS,)).fetchall()
        raise AssertionError("slow query completed")
    with mock.patch.object(SpendLedger, "_cat_dec", slow_projection):
        try:
            budget.spent_since(datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"), deadline_s=TIME_BUDGET)
        except ledger_read.LedgerQueryDeadline:
            return
    raise AssertionError("real timeout did not raise deadline")


def absent_calls_table_rule_is_unchanged():
    for mode in ("admit", "partial"):
        with tempfile.TemporaryDirectory(dir=config.HOME) as home:
            environment = dict(os.environ, HOME=home, SPENDGUARD_HOME=home, PYTHONUSERBASE=home,
                               XDG_CONFIG_HOME=home, XDG_CACHE_HOME=home)
            subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__),
                           "test_intent_budget_read_on_uninitialised_ledger.py"), mode],
                           env=environment, check=True, capture_output=True, text=True)


CASES = (spent_since_on_damaged_schema_names_the_schema_error,
         spent_all_time_on_damaged_schema_names_the_schema_error,
         spent_by_job_on_damaged_schema_names_the_schema_error,
         meta_spent_since_on_damaged_schema_names_the_schema_error,
         intent_cap_refusal_chain_has_no_false_deadline,
         budget_cap_check_still_refuses_on_damaged_schema,
         genuine_timeout_still_reports_query_deadline,
         absent_calls_table_rule_is_unchanged)

if __name__ == "__main__":
    if len(sys.argv) > 1:
        next(case for case in CASES if case.__name__ == sys.argv[1])()
    else:
        failed = False
        for case in CASES:
            with tempfile.TemporaryDirectory(dir=config.HOME) as home:
                environment = dict(os.environ, HOME=home, SPENDGUARD_HOME=home, PYTHONUSERBASE=home,
                                   XDG_CONFIG_HOME=home, XDG_CACHE_HOME=home)
                result = subprocess.run([sys.executable, __file__, case.__name__], env=environment,
                                        capture_output=True, text=True)
            if result.returncode:
                failed = True
                print(f"[FAIL] {case.__name__}: {result.stderr.strip().splitlines()[-1]}")
            else:
                print(f"[OK] {case.__name__}")
        sys.exit(1 if failed else 0)
