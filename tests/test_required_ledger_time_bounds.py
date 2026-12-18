"""Required call-ledger bounds fail before opening a connection or executing SQL."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-required-ledger-time-bounds-")

import ast
import datetime
import tempfile
from pathlib import Path
from unittest.mock import patch

from test_ledger_absolute_time_bounds import (
    TIME_BOUND_AFTER, TIME_BOUND_AT, TIME_BOUND_BEFORE, TIME_BOUND_DAY, TIME_BOUND_LATER_DAY,
    canonical_time_result, load_legacy_time_reader,
    seed_absolute_time_ledger,
)
from spendguard import config
from spendguard.store.call_corpus import call_corpus_accessors as corpus
from spendguard.store.spend_search import ledger_read as ledger
from spendguard.store.money_ledger.ledger import validate_ledger_date_bounds

EARLY = "1970-01-01"
INTENT = "regression"
CASES = {
    "read_calibration_actuals": {"intent": INTENT, "since": EARLY, "until": TIME_BOUND_LATER_DAY},
    "read_intent_day_token_costs": {"intent_prefix": "%", "since_day": EARLY},
    "read_intent_routing_calls": {"intent_prefix": "%", "since": EARLY},
    "read_intent_day_model_billed_split": {"intent_prefix": "%", "since": EARLY},
    "read_receipt_lane_activity": {"since": EARLY},
    "read_receipt_truncation_groups": {"since": EARLY},
    "read_call_intent_cost": {"intent": INTENT, "since": EARLY},
    "read_call_metered_intents": {"since": EARLY},
    "count_recent_call_tests": {"intent": INTENT, "since": EARLY, "kinds": ("realtime",)},
    "read_lane_subscription_calls": {"since": EARLY, "valued": ("api",)},
    "read_realized_call_rates": {"intent": INTENT, "adopted_ts": EARLY},
}


def assert_required_bound(parameter, action, *args, absent=(), **kwargs):
    try:
        action(*args, **kwargs)
    except ledger.LedgerTimeBoundError as error:
        assert isinstance(error, ledger.LedgerTimeBoundRequired), type(error)
        assert parameter in str(error), str(error)
        for name in absent:
            assert name not in str(error), str(error)
    else:
        raise AssertionError(f"missing required bound accepted: {parameter}")


def check_invalid_intent_day_boundary(path):
    for invalid_day in ("yesterday", "2026-12-10T12:00:00+00:00", 12345):
        try:
            validate_ledger_date_bounds(since=invalid_day)
        except Exception as legacy_error:
            expected_class = type(legacy_error)
        else:
            raise AssertionError(("legacy validation accepted", invalid_day))
        with patch.object(ledger, "_ledger_read_connection", side_effect=AssertionError("connection opened")) as opened:
            try:
                ledger.read_intent_day_token_costs("%", invalid_day, path=path)
            except Exception as current_error:
                assert type(current_error) is expected_class, (invalid_day, type(current_error), expected_class)
            else:
                raise AssertionError(("invalid day accepted", invalid_day))
            opened.assert_not_called()


def check_required_reader_bounds(path):
    legacy = load_legacy_time_reader()
    with patch.object(config, "db_path", return_value=path):
        assert canonical_time_result(ledger.read_calibration_actuals(chain="missing", path=path)) == canonical_time_result(
            legacy.read_calibration_actuals(chain="missing", path=path))
    with patch.object(ledger, "_ledger_read_connection", side_effect=AssertionError("connection opened")) as opened:
        assert_required_bound("since", ledger.stream_lane_subscription_calls, None, (), path=path)
        opened.assert_not_called()
    for name, arguments in CASES.items():
        reader = getattr(ledger, name)
        parameters = ("since", "until") if name == "read_calibration_actuals" else tuple(
            key for key in ("since", "since_day", "adopted_ts") if key in arguments)
        for parameter in parameters:
            with patch.object(ledger, "_ledger_read_connection", side_effect=AssertionError("connection opened")) as opened:
                absent = ({"since", "until"} - {parameter}) if name == "read_calibration_actuals" else ()
                assert_required_bound(parameter, reader, absent=absent, **{**arguments, parameter: None}, path=path)
                opened.assert_not_called()
        if name == "read_calibration_actuals":
            with patch.object(ledger, "_ledger_read_connection", side_effect=AssertionError("connection opened")) as opened:
                try:
                    reader(intent=INTENT, since=None, until=None, path=path)
                except ledger.LedgerTimeBoundRequired as error:
                    assert "since" in str(error) and "until" in str(error), str(error)
                else:
                    raise AssertionError("missing bounds accepted")
                opened.assert_not_called()
        if name == "read_lane_subscription_calls":
            with patch.object(ledger, "_ledger_read_connection", side_effect=AssertionError("connection opened")) as opened:
                assert_required_bound("since", reader, since=None, valued=(), path=path)
                opened.assert_not_called()
        with patch.object(config, "db_path", return_value=path):
            assert canonical_time_result(reader(**arguments, path=path)), name
            for parameter in parameters:
                empty = {**arguments, parameter: ""}
                if name == "read_calibration_actuals" and parameter == "until":
                    latest = max(datetime.datetime.fromisoformat(value).replace(tzinfo=datetime.timezone.utc)
                                 for value in (TIME_BOUND_DAY, TIME_BOUND_BEFORE, TIME_BOUND_AT,
                                               TIME_BOUND_AFTER, TIME_BOUND_LATER_DAY))
                    expected = reader(**{**empty, parameter: (latest + datetime.timedelta(days=1)).isoformat()}, path=path)
                else:
                    expected = getattr(legacy, name)(**empty, path=path)
                assert canonical_time_result(reader(**empty, path=path)) == canonical_time_result(expected), (name, parameter)


def check_corpus_required_bounds(path):
    connection = config.open_ledger_connection(path)
    class RecordingConnection:
        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.executions = []
        def execute(self, *args):
            self.executions.append(args)
            return self.wrapped.execute(*args)
    recorded = RecordingConnection(connection)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(calls)")}
    totals = ledger._read_incomplete_settlement_totals
    def invoke_total(bound, family):
        return corpus.query_intent_spend_total(recorded, columns, bound, INTENT, family,
            ledger._prefer_nano_else_legacy_column, {"cost": ledger.CALL_COST_NANO_COLUMN}, ledger.NANO_USD_PER_USD)
    def invoke_settlement(bound, family):
        return corpus.check_family_intent_settlements(recorded, bound, INTENT, family, totals, ledger.LedgerSettlementIncomplete)
    for family in (False, True):
        for action, parameter in ((invoke_total, "cut"), (invoke_settlement, "since")):
            recorded.executions.clear()
            assert_required_bound(parameter, action, None, family)
            assert not recorded.executions, (parameter, family)
            assert action(EARLY, family) == action("", family)
        assert invoke_total(EARLY, family) > 0
    connection.execute("UPDATE calls SET settlement_complete=0 WHERE id=?", ("0",))
    connection.commit()
    for family in (False, True):
        for bound in (EARLY, ""):
            try:
                invoke_settlement(bound, family)
            except ledger.LedgerSettlementIncomplete:
                pass
            else:
                raise AssertionError(("incomplete settlement hidden", family, bound))
    connection.close()


# These contracts are outside the owner's thirteen-reader decision.
REQUIRED_BOUND_EXCLUSIONS = {
    ("normalize_ledger_bound_or_default", "value"): "This helper substitutes its supplied default.",
    ("read_represented_call_cell", "day"): "This reader uses day equality rather than a time window.",
}


def check_required_bound_structure():
    source_paths = (Path(ledger.__file__), Path(corpus.__file__))
    found = set()
    for source in source_paths:
        for function in ast.parse(source.read_text()).body:
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            positional = function.args.posonlyargs + function.args.args
            required = {arg.arg for arg in positional[:len(positional) - len(function.args.defaults)]}
            required.update(arg.arg for arg, default in zip(function.args.kwonlyargs, function.args.kw_defaults)
                            if default is None)
            normalized = {node.args[0].id for node in ast.walk(function)
                          if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                          and node.func.id == "normalize_ledger_time_bound" and node.args
                          and isinstance(node.args[0], ast.Name) and node.args[0].id in required}
            if function.name == "read_calibration_actuals":
                normalized.update(("since", "until"))
            for parameter in normalized:
                key = (function.name, parameter)
                if key in REQUIRED_BOUND_EXCLUSIONS:
                    found.add(key)
                    continue
                calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)
                         and isinstance(node.func, ast.Name) and (
                             (node.func.id == "require_ledger_time_bound" and node.args
                              and isinstance(node.args[0], ast.Name) and node.args[0].id == parameter)
                             or (node.func.id == "require_ledger_time_bounds" and any(
                                 keyword.arg == parameter and isinstance(keyword.value, ast.Name)
                                 and keyword.value.id == parameter for keyword in node.keywords)))]
                assert calls, key
                normalization = [node for node in ast.walk(function) if isinstance(node, ast.Call)
                                 and isinstance(node.func, ast.Name) and node.func.id == "normalize_ledger_time_bound"
                                 and node.args and isinstance(node.args[0], ast.Name) and node.args[0].id == parameter]
                assert normalization and normalization[0].lineno < calls[0].lineno, key
                sql_calls = [node.lineno for node in ast.walk(function) if isinstance(node, ast.Call)
                             and ((isinstance(node.func, ast.Attribute) and node.func.attr == "execute")
                                  or (isinstance(node.func, ast.Name) and node.func.id in
                                      {"_ledger_read_connection", "read_ledger_rows", "read_ledger_sql", "read_ledger_count"}))]
                assert not sql_calls or calls[0].lineno < min(sql_calls), key
    assert found == set(REQUIRED_BOUND_EXCLUSIONS), found


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "required-bounds.sqlite"
        seed_absolute_time_ledger(database)
        check_invalid_intent_day_boundary(database)
        check_required_reader_bounds(database)
        check_corpus_required_bounds(database)
    check_required_bound_structure()
    print("OK required ledger time bounds")
