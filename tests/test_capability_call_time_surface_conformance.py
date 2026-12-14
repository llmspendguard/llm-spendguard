"""Cross-surface call-time disclosure against an independently specified boundary."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-call-time-surface-conformance-")
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_call_day_start_boundary import (BOUNDARY_DAY, BOUNDARY_EMPTY_DAY,
    BOUNDARY_START, BOUNDARY_LATER, BOUNDARY_PREVIOUS_DAY, BOUNDARY_NEXT_DAY,
    seed_boundary_partition_ledger)
from spendguard import config, route_realized, get_call_time_disclosure, CallTimeDisclosure
from spendguard.interface.cli import ledger_read_cli
from spendguard.interface.capability_registry import load_capability_registry
from spendguard.interface.mcp_server import (capability_ledger_read_operation,
    capability_route_realized_operation)
from spendguard.store.spend_search import ledger_read
from spendguard.store.spend_search.call_time_disclosure import (
    CALL_TIME_INSTANT_GRANULARITY, CALL_TIME_DAY_GRANULARITY,
)
from spendguard.store.money_ledger.ledger import SpendLedger

DISCLOSURE_KEY = "call_time_disclosure"
DISCLOSURE_RULE = "calls-day-start-utc"
SURFACE_INTENT = "boundary"
SURFACE_PREFIX = "boundary%"
SURFACE_CASES = ((BOUNDARY_LATER, BOUNDARY_DAY, 1, False),
                 (BOUNDARY_START, BOUNDARY_DAY, 1, True),
                 (BOUNDARY_DAY, BOUNDARY_DAY, 1, True),
                 (BOUNDARY_EMPTY_DAY, BOUNDARY_EMPTY_DAY, 0, True),
                 (None, None, None, None))
SURFACE_DAY_CASES = ((BOUNDARY_PREVIOUS_DAY, BOUNDARY_PREVIOUS_DAY, 1, True),
                     (BOUNDARY_DAY, BOUNDARY_DAY, 1, True),
                     (BOUNDARY_NEXT_DAY, BOUNDARY_NEXT_DAY, 1, True),
                     (BOUNDARY_EMPTY_DAY, BOUNDARY_EMPTY_DAY, 0, True),
                     (None, None, None, None))
SURFACE_OPERATIONS = {
    "read_recent_calls": "calls",
    "read_filtered_ledger_count": "count",
    "read_intent_day_token_costs": "intent-day-token-costs",
    "read_intent_routing_calls": "intent-routing-calls",
    "read_intent_day_model_billed_split": "intent-day-model-billed-split",
    "route_realized_report": "route-realized",
}


def expected_surface_boundary_disclosure(bound, day, count, included, parameter):
    bounds = [] if bound is None else [{"parameter": parameter, "operator": ">=",
        "bound_text": bound, "day": day, "day_resolution_rows": count, "included": included,
        "granularity": (CALL_TIME_DAY_GRANULARITY if parameter == "since_day"
                        else CALL_TIME_INSTANT_GRANULARITY)}]
    return {"rule_id": DISCLOSURE_RULE, "bounds": bounds, "no_bounds": bound is None}


def invoke_surface_boundary_api(name, bound, path):
    if name == "route_realized_report":
        return route_realized.route_realized_report(SURFACE_INTENT, since=bound)
    reader = getattr(ledger_read, name)
    if name == "read_recent_calls":
        return reader(since=bound, path=path)
    if name == "read_filtered_ledger_count":
        return reader(table="calls", since=bound, path=path)
    return reader(SURFACE_PREFIX, bound, path=path)


def invoke_surface_boundary_transport(name, bound, path, surface):
    operation = SURFACE_OPERATIONS[name]
    route = name == "route_realized_report"
    arguments = {"intent": SURFACE_INTENT} if route else {"operation": operation, "path": str(path)}
    if name == "read_filtered_ledger_count":
        arguments["table"] = "calls"
    if name.startswith("read_intent_"):
        arguments["intent_prefix"] = SURFACE_PREFIX
    parameter = "since_day" if name == "read_intent_day_token_costs" else "since"
    if bound is not None:
        arguments[parameter] = bound
    if surface == "mcp":
        return (capability_route_realized_operation(arguments) if route
                else capability_ledger_read_operation(arguments))
    cli_args = ([] if route else [operation])
    for key, value in arguments.items():
        if key != "operation":
            cli_args.extend(("--" + key.replace("_", "-"), value))
    if route:
        cli_args.append("--json")
    output = StringIO()
    with redirect_stdout(output):
        status = route_realized.cmd(cli_args) if route else ledger_read_cli(cli_args)
    if status:
        raise ValueError(output.getvalue())
    return json.loads(output.getvalue())


def check_capability_call_time_surface_conformance():
    failures = []
    actual_declared = {variant.reference for capability in load_capability_registry()
                       for variant in capability.variants if variant.result_contract == DISCLOSURE_RULE}
    expected_declared = {f"spendguard.ledger_read:{name}" for name in SURFACE_OPERATIONS
                         if name != "route_realized_report"}
    expected_declared.add("spendguard.route_realized:route_realized_report")
    if actual_declared != expected_declared:
        failures.append(("registry declarations", actual_declared, expected_declared))
    exercised = {surface: set() for surface in ("api", "mcp", "cli")}
    unreviewed = []
    with TemporaryDirectory(prefix="call-time-surface-") as directory:
        path = Path(directory) / "ledger.sqlite"
        seed_boundary_partition_ledger(path)
        SpendLedger(db_path=path)
        with patch.object(config, "db_path", return_value=path), \
             patch.object(route_realized, "get_db_path", return_value=path):
            for name in SURFACE_OPERATIONS:
                cases = SURFACE_DAY_CASES if name == "read_intent_day_token_costs" else SURFACE_CASES
                for bound, day, count, included in cases:
                    parameter = "since_day" if name == "read_intent_day_token_costs" else "since"
                    expected = expected_surface_boundary_disclosure(bound, day, count, included, parameter)
                    results = {}
                    for surface in exercised:
                        try:
                            if bound is None and name.startswith("read_intent_"):
                                try:
                                    if surface == "api":
                                        invoke_surface_boundary_api(name, bound, path)
                                    else:
                                        invoke_surface_boundary_transport(name, bound, path, surface)
                                except (ledger_read.LedgerTimeBoundRequired, ValueError) as error:
                                    assert parameter in str(error), (surface, error)
                                    assert isinstance(error, ledger_read.LedgerTimeBoundRequired) or (
                                        surface == "cli" and "LedgerTimeBoundRequired" in str(error))
                                    exercised[surface].add(name)
                                    continue
                                raise AssertionError((name, surface, "required bound accepted"))
                            if surface == "api":
                                result = invoke_surface_boundary_api(name, bound, path)
                                disclosure = get_call_time_disclosure(result)
                                assert isinstance(disclosure, CallTimeDisclosure)
                                actual = disclosure.to_dict()
                            else:
                                result = invoke_surface_boundary_transport(name, bound, path, surface)
                                actual = result[DISCLOSURE_KEY]
                            exercised[surface].add(name)
                            results[surface] = actual
                            if actual != expected:
                                failures.append((name, bound, surface, actual, expected))
                            if surface == "api":
                                from spendguard.interface.capability_result_projection import print_capability_cli_result
                                output = StringIO()
                                with redirect_stdout(output):
                                    print_capability_cli_result({"result": {}, DISCLOSURE_KEY: actual}, "text")
                                text = output.getvalue()
                                assert text.count(actual["rule_id"]) == 1
                                for entry in actual["bounds"]:
                                    for field, value in entry.items():
                                        expected_text = ({True: "included", False: "excluded"}.get(value, value)
                                                         if field == "included" else value)
                                        assert str(expected_text) in text, (field, value, text)
                                if actual["no_bounds"]:
                                    assert "no bounds" in text
                        except (Exception, SystemExit) as error:
                            unreviewed.append((name, bound, surface, type(error).__name__, str(error)))
                    if len(results) == len(exercised) and len({json.dumps(value, sort_keys=True) for value in results.values()}) != 1:
                        failures.append((name, bound, "surface mismatch", results))
            for operation in ("metrics", "event"):
                args = {"operation": operation, "path": str(path), "event_id": "absent"}
                try:
                    api_result = (ledger_read.ledger_read_metrics() if operation == "metrics"
                                  else ledger_read.read_ledger_event("absent", path=path))
                    try:
                        get_call_time_disclosure(api_result)
                    except LookupError:
                        pass
                    else:
                        raise AssertionError((operation, "non-declaring API"))
                    assert DISCLOSURE_KEY not in capability_ledger_read_operation(args), operation
                    cli_args = [operation, "--path", str(path)]
                    if operation == "event":
                        cli_args += ["--event-id", "absent"]
                    output = StringIO()
                    with redirect_stdout(output):
                        assert ledger_read_cli(cli_args) == 0
                    assert DISCLOSURE_KEY not in json.loads(output.getvalue()), operation
                except Exception as error:
                    failures.append((operation, "non-declaring surface", str(error)))
            empty = expected_surface_boundary_disclosure(None, None, None, None, "since")
            try:
                api_count = ledger_read.read_filtered_ledger_count(table="spend_events", path=path)
                assert get_call_time_disclosure(api_count).to_dict() == empty
                assert capability_ledger_read_operation({"operation": "count", "table": "spend_events",
                    "path": str(path)})[DISCLOSURE_KEY] == empty
                output = StringIO()
                with redirect_stdout(output):
                    assert ledger_read_cli(["count", "--table", "spend_events", "--path", str(path)]) == 0
                assert json.loads(output.getvalue())[DISCLOSURE_KEY] == empty
            except Exception as error:
                failures.append(("non-calls count", type(error).__name__, str(error)))
            try:
                with patch.object(route_realized, "get_db_path", return_value=path / "missing"):
                    assert get_call_time_disclosure(route_realized.route_realized_report(SURFACE_INTENT)).to_dict() == empty
                    assert capability_route_realized_operation({"intent": SURFACE_INTENT})[DISCLOSURE_KEY] == empty
                    output = StringIO()
                    with redirect_stdout(output):
                        assert route_realized.cmd(["--intent", SURFACE_INTENT, "--json"]) == 0
                    assert json.loads(output.getvalue())[DISCLOSURE_KEY] == empty
            except Exception as error:
                failures.append(("missing ledger", type(error).__name__, str(error)))
            for bound, expected_words in ((BOUNDARY_LATER, (BOUNDARY_DAY, "1", "included")),
                                          (None, ("no", "bound"))):
                try:
                    args = ["--intent", SURFACE_INTENT]
                    if bound is not None:
                        args += ["--since", bound]
                    output = StringIO()
                    with redirect_stdout(output):
                        assert route_realized.cmd(args) == 0
                    lines = output.getvalue().lower().splitlines()
                    assert any(all(word.lower() in line for word in expected_words)
                               for line in lines), lines
                    if bound is not None:
                        assert any(("not included" in line or "included: false" in line)
                                   and BOUNDARY_DAY in line for line in lines), lines
                except Exception as error:
                    failures.append(("route text", bound, type(error).__name__, str(error)))
    print(f"coverage: declared={len(SURFACE_OPERATIONS)} " +
          " ".join(f"{surface}={len(names)}" for surface, names in exercised.items()) +
          f" unreviewed={len(unreviewed)}")
    for issue in failures + unreviewed:
        print("FAIL", issue)
    assert not failures and not unreviewed, "call-time surface conformance incomplete"


if __name__ == "__main__":
    check_capability_call_time_surface_conformance()
