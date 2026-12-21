"""Regression coverage for absolute ledger time boundaries and legacy text ordering."""
import ast
import datetime
import hashlib
import importlib.util
import inspect
import math
import operator
from pathlib import Path
import sys
import re
import tempfile
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import calls, config
from spendguard.ledger import SpendLedger
from spendguard.store.spend_search import ledger_read

TIME_BOUND_FIXTURE = Path(__file__).parent / "fixtures" / "ledger_read_origin_main.txt"
TIME_BOUND_FIXTURE_SHA256 = "8a83947e2abf880cc758beca89f06d7be4bb7d439a8409f13cd447591c01ed06"
TIME_BOUND_FIXTURE_MODULE = "spendguard.store.spend_search.ledger_read_origin_main_fixture"
TIME_BOUND_DAY = "2026-12-10"
TIME_BOUND_BEFORE = TIME_BOUND_DAY + "T11:59:59+00:00"
TIME_BOUND_AT = TIME_BOUND_DAY + "T12:00:00+00:00"
TIME_BOUND_AFTER = TIME_BOUND_DAY + "T12:00:01+00:00"
TIME_BOUND_LATER_DAY = "2026-12-11"
TIME_BOUND_AWARE = datetime.datetime.fromisoformat(TIME_BOUND_AT)
TIME_BOUND_EPOCH = TIME_BOUND_AWARE.timestamp()
TIME_BOUND_DATABASE = "absolute-time.sqlite"
TIME_BOUND_READER_SOURCE = Path(ledger_read.__file__)
TIME_BOUND_SQL_COMPARISON = re.compile(r"\bts\s*(?:>=|<=|>|<)\s*\?", re.IGNORECASE)
TIME_BOUND_READER_PARAMETERS = {
    "read_incomplete_call_settlements": ("since",),
    "read_intent_routing_calls": ("since",),
    "read_intent_day_model_billed_split": ("since",),
    "read_filtered_ledger_count": ("since", "until"),
    "stream_decision_aggregate_records": ("since",),
    "read_recent_calls": ("since", "until"),
    "read_spend_aggregates": ("since", "until"),
    "read_advisor_evidence": ("as_of",),
    "read_receipt_lane_activity": ("since",),
    "read_receipt_truncation_groups": ("since",),
    "read_call_intent_cost": ("since",),
    "read_call_lane_outcomes": ("since",),
    "read_call_metered_intents": ("since",),
    "count_recent_call_tests": ("since",),
    "read_lane_subscription_calls": ("since",),
    "read_lane_fallback_costs": ("since",),
    "read_prompt_lint_evidence": ("since",),
    "read_routing_history_report": ("since", "as_of"),
    "read_calibration_calls": ("as_of",),
    "read_calibration_actuals": ("since", "until"),
}
TIME_BOUND_REQUIRED_ARGUMENTS = {
    "intent": "regression", "intent_prefix": "%", "executor": "api", "valued": ("api",),
    "meta_pattern": "spendguard:%", "columns": ("day",), "kinds": ("realtime",),
}


def load_legacy_time_reader():
    source = TIME_BOUND_FIXTURE.read_bytes()
    assert hashlib.sha256(source).hexdigest() == TIME_BOUND_FIXTURE_SHA256
    spec = importlib.util.spec_from_loader(TIME_BOUND_FIXTURE_MODULE, loader=None)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    exec(compile(source, str(TIME_BOUND_FIXTURE), "exec"), module.__dict__)
    return module


def seed_absolute_time_ledger(path):
    writer = SpendLedger(path, owned_connection=config.open_ledger_connection(path))
    for index, timestamp in enumerate((TIME_BOUND_DAY, TIME_BOUND_BEFORE, TIME_BOUND_AT, TIME_BOUND_AFTER,
                                       TIME_BOUND_LATER_DAY)):
        writer.record_event({"source": "regression", "occurred_at": timestamp, "provider": "api",
                             "kind": "realtime", "usd": index + 1})
    writer._conn.close()
    connection = config.open_ledger_connection(path)
    calls._ensure_call_observation_schema(connection)
    for index, timestamp in enumerate((TIME_BOUND_DAY, TIME_BOUND_BEFORE, TIME_BOUND_AT, TIME_BOUND_AFTER)):
        connection.execute(
            "INSERT INTO calls (id, ts, intent, provider, model, kind, executor, in_tok, out_tok, cost, "
            "finish, fell_from) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (str(index), timestamp, "regression", "api", "regression",
             "subscription" if index in (0, 3) else "realtime", "api", 1, 1, 1, "length", "fallback"),
        )
        connection.execute(f"UPDATE calls SET {ledger_read.CALL_COST_NANO_COLUMN} = ? WHERE id = ?",
                           (ledger_read.NANO_USD_PER_USD, str(index)))
        connection.execute("INSERT INTO decisions (day, ts, intent) VALUES (?, ?, ?)",
                           (timestamp, timestamp, "regression"))
    connection.commit()
    connection.close()


def extract_absolute_time_rows(rows):
    return tuple(dict(row) for row in rows)


def canonical_time_result(value):
    if isinstance(value, dict):
        return {key: canonical_time_result(item) for key, item in value.items()}
    if hasattr(value, "keys"):
        return {key: canonical_time_result(value[key]) for key in value.keys()}
    if isinstance(value, (tuple, list)) or inspect.isgenerator(value):
        return tuple(canonical_time_result(item) for item in value)
    return value


def project_legacy_time_reader_columns(value, reader_name, legacy):
    value = canonical_time_result(value)
    if reader_name == "read_recent_calls":
        return tuple({key: row[key] for key in legacy.RECENT_CALL_READ_COLUMNS} for row in value)
    return value


def invoke_time_reader(module, reader_name, boundary, bound, path):
    reader = getattr(module, reader_name)
    signature = inspect.signature(reader)
    arguments = {name: TIME_BOUND_REQUIRED_ARGUMENTS[name]
                 for name, parameter in signature.parameters.items()
                 if parameter.default is inspect.Parameter.empty and name not in TIME_BOUND_READER_PARAMETERS[reader_name]}
    for other in TIME_BOUND_READER_PARAMETERS[reader_name]:
        if other != boundary and signature.parameters[other].default is inspect.Parameter.empty:
            arguments[other] = None
    if reader_name == "read_calibration_actuals":
        arguments["until" if boundary == "since" else "since"] = (
            TIME_BOUND_LATER_DAY if boundary == "since" else "1970-01-01")
        arguments["intent"] = "regression"
    if bound is not None:
        arguments[boundary] = bound
    if "path" in signature.parameters:
        arguments["path"] = path
    with patch.object(config, "db_path", return_value=path):
        result = canonical_time_result(reader(**arguments))
    if reader_name == "read_routing_history_report":
        result.pop("window")
    return result


def check_all_time_reader_equivalences(legacy, path):
    functions = {node.name: node for node in ast.parse(TIME_BOUND_READER_SOURCE.read_text()).body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    def bound_operators(function, boundary, visited):
        if function.name in visited:
            return set()
        visited.add(function.name)
        operators = set()
        for node in ast.walk(function):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            if (node.func.id == "normalize_ledger_time_bound" and len(node.args) >= 2
                    and isinstance(node.args[0], ast.Name) and node.args[0].id == boundary
                    and isinstance(node.args[1], ast.Constant) and node.args[1].value == boundary):
                operators.add(node.args[2].value if len(node.args) > 2 and isinstance(node.args[2], ast.Constant)
                              else ">=" if len(node.args) == 2 else None)
            elif node.func.id in functions:
                operators.update(bound_operators(functions[node.func.id], boundary, visited))
        return operators

    for reader_name, boundaries in TIME_BOUND_READER_PARAMETERS.items():
        for boundary in boundaries:
            operators = bound_operators(functions[reader_name], boundary, set())
            assert operators and operators <= {">=", ">", "<=", "<"} and not (
                operators & {">=", ">"} and operators & {"<=", "<"}), ("unclassified time bound", reader_name, boundary, operators)
            for original in (TIME_BOUND_AT, TIME_BOUND_DAY, "", TIME_BOUND_AT.replace("+00:00", "Z"),
                             TIME_BOUND_AWARE.astimezone(datetime.timezone(datetime.timedelta(hours=5))).isoformat(),
                             (TIME_BOUND_AWARE + datetime.timedelta(microseconds=500000)).isoformat()):
                current = invoke_time_reader(ledger_read, reader_name, boundary, original, path)
                if original == "" and operators <= {"<=", "<"}:
                    try:
                        prior = invoke_time_reader(ledger_read, reader_name, boundary, None, path)
                    except ledger_read.LedgerTimeBoundRequired:
                        latest = max(datetime.datetime.fromisoformat(value).replace(tzinfo=datetime.timezone.utc)
                                     for value in (TIME_BOUND_DAY, TIME_BOUND_BEFORE, TIME_BOUND_AT,
                                                   TIME_BOUND_AFTER, TIME_BOUND_LATER_DAY))
                        prior = invoke_time_reader(ledger_read, reader_name, boundary,
                                                   (latest + datetime.timedelta(days=1)).isoformat(), path)
                else:
                    prior = invoke_time_reader(legacy, reader_name, boundary, original, path)
                assert project_legacy_time_reader_columns(current, reader_name, legacy) == project_legacy_time_reader_columns(
                    prior, reader_name, legacy), (
                    reader_name, boundary, original, current, prior)
            expected = invoke_time_reader(ledger_read, reader_name, boundary, TIME_BOUND_AT, path)
            for equivalent in (TIME_BOUND_EPOCH, int(TIME_BOUND_EPOCH), TIME_BOUND_AWARE):
                actual = invoke_time_reader(ledger_read, reader_name, boundary, equivalent, path)
                assert actual == expected, (reader_name, boundary, equivalent, actual, expected)
            zero = datetime.datetime.fromtimestamp(0, datetime.timezone.utc).isoformat(timespec="seconds")
            assert invoke_time_reader(ledger_read, reader_name, boundary, 0, path) == invoke_time_reader(
                ledger_read, reader_name, boundary, zero, path), (reader_name, boundary)


def check_all_time_readers_refuse_before_sql():
    for reader_name, boundaries in TIME_BOUND_READER_PARAMETERS.items():
        reader = getattr(ledger_read, reader_name)
        required = {name: TIME_BOUND_REQUIRED_ARGUMENTS[name]
                    for name, parameter in inspect.signature(reader).parameters.items()
                    if parameter.default is inspect.Parameter.empty and name not in boundaries}
        for boundary in boundaries:
            for invalid in (True, math.nan, math.inf, -math.inf, "yesterday", [], datetime.datetime.now()):
                arguments = {**required, boundary: invalid}
                for other in boundaries:
                    if other not in arguments and inspect.signature(reader).parameters[other].default is inspect.Parameter.empty:
                        arguments[other] = None
                with patch.object(ledger_read, "_ledger_read_connection", side_effect=AssertionError("SQL reached")):
                    try:
                        result = reader(**arguments)
                        if inspect.isgenerator(result):
                            tuple(result)
                    except ledger_read.LedgerTimeBoundError as error:
                        assert boundary in str(error), (reader_name, error)
                    else:
                        raise AssertionError((reader_name, boundary, invalid))



def check_independent_time_selections(path, settlement_path):
    # Expected counts come from the fixture rows, independently of ISO equivalence.
    expectations = {
        ("read_incomplete_call_settlements", "since"): ("dict_n", 2),
        ("read_intent_routing_calls", "since"): ("len", 2),
        ("read_intent_day_model_billed_split", "since"): ("n", 2),
        ("read_filtered_ledger_count", "since"): ("scalar", 0),
        ("read_filtered_ledger_count", "until"): ("scalar", 1),
        ("stream_decision_aggregate_records", "since"): ("len", 2),
        ("read_recent_calls", "since"): ("len", 2),
        ("read_recent_calls", "until"): ("len", 3),
        ("read_spend_aggregates", "since"): ("len", 0),
        ("read_spend_aggregates", "until"): ("len", 1),
        ("read_advisor_evidence", "as_of"): ("len", 4),
        ("read_receipt_lane_activity", "since"): ("n", 1),
        ("read_receipt_truncation_groups", "since"): ("n", 2),
        ("read_call_intent_cost", "since"): ("scalar", 2.0),
        ("read_call_lane_outcomes", "since"): ("n", 2),
        ("read_call_metered_intents", "since"): ("n", 1),
        ("count_recent_call_tests", "since"): ("scalar", 1),
        ("read_lane_subscription_calls", "since"): ("len", 1),
        ("read_lane_fallback_costs", "since"): ("n", 2),
        ("read_prompt_lint_evidence", "since"): ("len", 2),
        ("read_routing_history_report", "since"): ("jobs", 2),
        ("read_routing_history_report", "as_of"): ("jobs", 3),
        ("read_calibration_calls", "as_of"): ("len", 3),
        ("read_calibration_actuals", "since"): ("len", 2),
        ("read_calibration_actuals", "until"): ("len", 3),
    }
    assert set(expectations) == {(name, bound) for name, bounds in TIME_BOUND_READER_PARAMETERS.items()
                                 for bound in bounds}
    for (name, bound), (metric, expected) in expectations.items():
        database = settlement_path if name == "read_incomplete_call_settlements" else path
        result = invoke_time_reader(ledger_read, name, bound, TIME_BOUND_EPOCH, database)
        actual = (len(result) if metric == "len" else result[0]["n"] if metric == "n" else
                  result["totals"]["jobs"] if metric == "jobs" else result["n"] if metric == "dict_n" else result)
        assert actual == expected, (name, bound, actual, expected)
        # Identity mutation reproduces the former raw-number binding at each site.
        with patch.object(ledger_read, "normalize_ledger_time_bound", side_effect=lambda value, *args: value):
            try:
                mutated = invoke_time_reader(ledger_read, name, bound, TIME_BOUND_EPOCH, database)
            except (TypeError, ValueError):
                continue
        assert mutated != result, ("normalizer mutation survived", name, bound)


def check_fractional_operator_time_bounds():
    fractional = TIME_BOUND_AWARE + datetime.timedelta(microseconds=500000)
    fractional_iso = fractional.isoformat()
    rows = (TIME_BOUND_BEFORE, TIME_BOUND_AT, TIME_BOUND_AFTER)
    operators = {">=": operator.ge, ">": operator.gt, "<=": operator.le, "<": operator.lt}
    for comparison, compare in operators.items():
        expected = tuple(row for row in rows if compare(row, fractional_iso))
        for value in (fractional.timestamp(), fractional):
            normalized = ledger_read.normalize_ledger_time_bound(value, "bound", comparison)
            bound = ledger_read.bind_ledger_time_bound(normalized)
            actual = tuple(row for row in rows if compare(row, bound))
            assert actual == expected, (comparison, value, actual, expected)
        wrong = TIME_BOUND_AT if comparison in (">=", "<") else TIME_BOUND_AFTER
        assert tuple(row for row in rows if compare(row, wrong)) != expected, comparison
        whole = ledger_read.normalize_ledger_time_bound(TIME_BOUND_AWARE, "bound", comparison)
        assert ledger_read.bind_ledger_time_bound(whole) == TIME_BOUND_AT


def check_attribution_fractional_legacy_bindings():
    legacy = load_legacy_time_reader()
    fractions = (0.0, 0.000001, 0.1, 0.5, 0.999999)
    bases = (-1000000000, -1, 0, 1000000000, 2**35)
    comparisons = 0
    for base in bases:
        for fraction in fractions:
            value = base + fraction
            captured = []
            for module in (legacy, ledger_read):
                with patch.object(module, "_read_complete_grouped_report", return_value=()) as query:
                    module.read_cc_attribution_evidence(((value, value),))
                    captured.append(query.call_args_list[1].args[1])
            assert captured[0] == captured[1], (value, captured)
            comparisons += len(captured[0])
    start = ledger_read.normalize_ledger_time_bound(0.1, "window_start")
    event = datetime.datetime.fromtimestamp(0.5, datetime.timezone.utc).isoformat()
    assert event >= ledger_read.bind_ledger_time_bound(start, precision="fractional")
    assert not event >= ledger_read.bind_ledger_time_bound(start, precision="second")
    print(f"attribution differential: {comparisons} bound comparisons; second-precision mutation rejected")


def check_iso_offset_time_bounds():
    offset = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    local = TIME_BOUND_AWARE.astimezone(offset)
    cases = (local.isoformat(), TIME_BOUND_AT.replace("+00:00", "Z"),
             TIME_BOUND_AT.replace("T", "t"))
    for original in cases:
        bound = ledger_read.bind_ledger_time_bound(
            ledger_read.normalize_ledger_time_bound(original, "bound", ">="))
        assert bound == original, (original, bound)
    for original in (TIME_BOUND_AT, TIME_BOUND_DAY, TIME_BOUND_DAY + "T12:00:00", ""):
        bound = ledger_read.bind_ledger_time_bound(
            ledger_read.normalize_ledger_time_bound(original, "bound", ">="))
        assert bound == original, original
    for raw in (TIME_BOUND_AT, TIME_BOUND_EPOCH):
        try:
            ledger_read.bind_ledger_time_bound(raw)
        except (TypeError, ValueError):
            pass
        else:
            raise AssertionError(("raw time bound accepted", raw))


def check_realized_rate_adoption_time(path):
    fractional_epoch = (TIME_BOUND_AWARE + datetime.timedelta(microseconds=500000)).timestamp()
    whole = ledger_read.read_realized_call_rates("regression", TIME_BOUND_EPOCH, path=path)
    fractional = ledger_read.read_realized_call_rates("regression", fractional_epoch, path=path)
    assert (whole["before_n"], whole["after_n"]) == (2, 2)
    assert (fractional["before_n"], fractional["after_n"]) == (3, 1)
    assert (fractional["before_rate"], fractional["after_rate"]) == (1, 1)
    # Reproduce the old projection's direct numeric bindings, without its new boundary.
    with patch.object(ledger_read, "normalize_ledger_time_bound", side_effect=lambda value, *args: value), \
         patch.object(ledger_read, "bind_ledger_time_bound", side_effect=lambda value: value):
        raw = ledger_read.read_realized_call_rates("regression", fractional_epoch, path=path)
    assert (raw["before_n"], raw["after_n"]) != (3, 1), raw

def inspect_literal_time_comparisons(source):
    """Check direct named bounds in timestamp SQL; dynamic aliases need separate review."""
    tree = ast.parse(source)
    module_strings = {node.targets[0].id: node.value.value for node in tree.body
                      if isinstance(node, ast.Assign) and len(node.targets) == 1
                      and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Constant)
                      and isinstance(node.value.value, str)}
    missing = []
    for function in tree.body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        parameters = {arg.arg for arg in (*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs)}
        bound_names = parameters & {"since", "until", "as_of"}
        if not bound_names:
            continue
        strings = [node.value for node in ast.walk(function)
                   if isinstance(node, ast.Constant) and isinstance(node.value, str)]
        strings += [module_strings[node.id] for node in ast.walk(function)
                    if isinstance(node, ast.Name) and node.id in module_strings]
        # Include formatted SQL and the (column, operator, value) tuple construction.
        timestamp_sql = any(TIME_BOUND_SQL_COMPARISON.search(value) for value in strings)
        dynamic_column = "ts" in strings and any(op in strings for op in (">=", "<=", ">", "<"))
        if not (timestamp_sql or dynamic_column):
            continue
        for name in sorted(bound_names):
            assignments = [(index, node) for index, node in enumerate(function.body)
                           if isinstance(node, ast.Assign) and len(node.targets) == 1
                           and isinstance(node.targets[0], ast.Name) and node.targets[0].id == name]
            if not assignments:
                missing.append((function.name, name))
                continue
            index, assignment = assignments[0]
            call = assignment.value
            normal = (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                      and call.func.id == "normalize_ledger_time_bound" and call.args
                      and isinstance(call.args[0], ast.Name) and call.args[0].id == name)
            preceding_reads = any(isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load)
                                  for statement in function.body[:index] for node in ast.walk(statement))
            subsequent_writes = any(isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Store)
                                    for statement in function.body[index + 1:] for node in ast.walk(statement))
            if not normal or preceding_reads or subsequent_writes:
                missing.append((function.name, name))
    return missing


def check_literal_time_comparison_guard():
    assert not inspect_literal_time_comparisons(TIME_BOUND_READER_SOURCE.read_text())
    mutations = (
        "def reader(since):\n    return ('SELECT * FROM calls WHERE ts >= ?', since)\n",
        "def reader(since):\n    normalize_ledger_time_bound(since, 'since')\n"
        "    return ('SELECT * FROM calls WHERE ts >= ?', since)\n",
        "SQL = 'SELECT * FROM calls WHERE ts >= ?'\n"
        "def reader(since):\n    return (SQL, since)\n",
        "def reader(since):\n    column = 'ts'\n    operator = '>='\n"
        "    return (f'{column} {operator} ?', since)\n",
        "def reader(since):\n    since = normalize_ledger_time_bound(since, 'since')\n"
        "    since = original\n    return ('ts >= ?', since)\n",
        "def reader(since):\n    saved = since\n    since = normalize_ledger_time_bound(since, 'since')\n"
        "    return ('ts >= ?', saved)\n",
    )
    for mutation in mutations:
        assert inspect_literal_time_comparisons(mutation) == [("reader", "since")], mutation


def check_absolute_time_bound_regressions():
    legacy = load_legacy_time_reader()
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-bounds-test-") as directory:
        path = Path(directory) / TIME_BOUND_DATABASE
        seed_absolute_time_ledger(path)
        check_realized_rate_adoption_time(path)
        check_all_time_reader_equivalences(legacy, path)
        settlement_path = Path(directory) / "settlements.sqlite"
        seed_absolute_time_ledger(settlement_path)
        connection = config.open_ledger_connection(settlement_path)
        connection.execute("UPDATE calls SET settlement_complete = 0")
        connection.commit()
        connection.close()
        check_independent_time_selections(path, settlement_path)
        for bound in (TIME_BOUND_AT, TIME_BOUND_DAY, ""):
            for parameter in ("since", "until"):
                options = {parameter: bound, "path": path}
                if parameter == "until" and bound == "":
                    expected = ledger_read.read_recent_calls(path=path)
                    assert expected
                else:
                    expected = legacy.read_recent_calls(**options)
                assert project_legacy_time_reader_columns(ledger_read.read_recent_calls(**options),
                    "read_recent_calls", legacy) == project_legacy_time_reader_columns(
                    expected, "read_recent_calls", legacy), options
        # A date-only row sorts before the same day's timestamp: since excludes it; until includes it.
        assert TIME_BOUND_DAY not in [row["ts"] for row in legacy.read_recent_calls(since=TIME_BOUND_AT, path=path)]
        assert TIME_BOUND_DAY in [row["ts"] for row in legacy.read_recent_calls(until=TIME_BOUND_AT, path=path)]
        for bound in (int(TIME_BOUND_EPOCH), TIME_BOUND_EPOCH, TIME_BOUND_AWARE):
            actual = ledger_read.read_recent_calls(since=bound, path=path)
            assert {row["ts"] for row in actual} == {TIME_BOUND_AT, TIME_BOUND_AFTER}, bound
        assert {row["ts"] for row in legacy.read_recent_calls(since=TIME_BOUND_EPOCH, path=path)} != {
            TIME_BOUND_AT, TIME_BOUND_AFTER}
        for parameter in ("since", "until"):
            for invalid in (True, False, math.nan, math.inf, -math.inf, "yesterday", [], datetime.datetime.now()):
                with patch.object(ledger_read, "read_ledger_rows", side_effect=AssertionError("SQL reached")):
                    try:
                        ledger_read.read_recent_calls(path=path, **{parameter: invalid})
                    except ledger_read.LedgerTimeBoundError as error:
                        assert parameter in str(error)
                    else:
                        raise AssertionError((parameter, invalid))
        assert len(ledger_read.read_recent_calls(since=0, path=path)) == 4
        assert len(ledger_read.read_recent_calls(until=0, path=path)) == 0


if __name__ == "__main__":
    check_absolute_time_bound_regressions()
    check_all_time_readers_refuse_before_sql()
    check_fractional_operator_time_bounds()
    check_attribution_fractional_legacy_bindings()
    check_iso_offset_time_bounds()
    check_literal_time_comparison_guard()
    print("ledger absolute time bound regressions passed")
