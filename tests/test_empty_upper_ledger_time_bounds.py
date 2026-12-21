"""Empty upper bounds omit the upper predicate without changing lower bounds."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-empty-upper-ledger-time-bounds-")
import ast
import tempfile
from pathlib import Path
from unittest.mock import patch

from test_ledger_absolute_time_bounds import (
    TIME_BOUND_AT, TIME_BOUND_LATER_DAY, canonical_time_result, load_legacy_time_reader,
    project_legacy_time_reader_columns, seed_absolute_time_ledger,
)
from spendguard import config
from spendguard.store.spend_search import ledger_read as ledger

INTENT = "regression"
EARLY = "1970-01-01"


def check_empty_upper_readers(path):
    readers = (
        ("read_filtered_ledger_count", "until", {"table": ledger.LEDGER_CALLS_TABLE}),
        ("read_recent_calls", "until", {}),
        ("read_spend_aggregates", "until", {}),
        ("read_advisor_evidence", "as_of", {}),
        ("read_calibration_calls", "as_of", {"meta_pattern": "spendguard:%"}),
        ("read_calibration_actuals", "until", {"intent": INTENT, "since": EARLY}),
    )
    failures = []
    with patch.object(config, "db_path", return_value=path):
        for name, parameter, options in readers:
            reader = getattr(ledger, name)
            omitted = {parameter: TIME_BOUND_LATER_DAY} if name == "read_calibration_actuals" else {}
            expected = canonical_time_result(reader(**options, **omitted, path=path))
            actual = canonical_time_result(reader(**options, **{parameter: ""}, path=path))
            assert expected, name
            if actual != expected:
                failures.append(name)
            limited = canonical_time_result(reader(**options, **{parameter: EARLY}, path=path))
            assert limited != expected, (name, "explicit upper bound")
        connection = config.open_ledger_connection(path)
        def route_rows(bound):
            clause, args = ledger._route_realized_where_clause(INTENT, as_of=bound)
            return connection.execute("SELECT id FROM calls WHERE " + clause, args).fetchall()
        expected = route_rows(None)
        assert expected and route_rows(TIME_BOUND_AT) != expected
        if route_rows("") != expected:
            failures.append("_route_realized_where_clause")
        connection.close()
        legacy = load_legacy_time_reader()
        for name in ("read_filtered_ledger_count", "read_recent_calls", "read_spend_aggregates", "read_calibration_actuals"):
            options = {"since": "", "path": path}
            if name == "read_calibration_actuals":
                options.update(intent=INTENT, until=TIME_BOUND_LATER_DAY)
            assert project_legacy_time_reader_columns(getattr(ledger, name)(**options), name, legacy) == canonical_time_result(
                getattr(legacy, name)(**options)), (name, "lower bound")
        connection = config.open_ledger_connection(path)
        connection.execute("UPDATE calls SET ts=NULL WHERE id=?", ("0",))
        connection.commit()
        connection.close()
        assert len(ledger.read_recent_calls(since="", path=path)) + 1 == len(ledger.read_recent_calls(path=path))
        assert project_legacy_time_reader_columns(ledger.read_recent_calls(since="", path=path),
                                                  "read_recent_calls", legacy) == canonical_time_result(
            legacy.read_recent_calls(since="", path=path))
        try:
            ledger.read_calibration_actuals(intent=INTENT, since=EARLY, until=None, path=path)
        except ledger.LedgerTimeBoundRequired:
            pass
        else:
            raise AssertionError("until=None accepted")
    assert not failures, ("empty upper bounds filtered rows", failures)


def check_reader_empty_comparisons():
    tree = ast.parse(Path(ledger.__file__).read_text())
    for function in tree.body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) or not (
                function.name.startswith("read_") or function.name == "_route_realized_where_clause"):
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Compare):
                operands = [node.left, *node.comparators]
                assert not (any(isinstance(item, ast.Name) and item.id in {"until", "as_of"}
                                for item in operands)
                            and any(isinstance(item, ast.Constant) and item.value == "" for item in operands)), function.name


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "empty-upper.sqlite"
        seed_absolute_time_ledger(database)
        check_empty_upper_readers(database)
    check_reader_empty_comparisons()
    print("OK empty upper ledger time bounds")
