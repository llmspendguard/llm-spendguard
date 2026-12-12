"""Guard ledger read-boundary modules only; no claim is made about other modules.

Inventories comparisons, including reversed operands and BETWEEN, and traces
bound calls to SQL parameters. It does not prove individual placeholder-to-bound
association or operator compatibility. Dynamic SQL sites are inventoried.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ledger-time-binding-structure-")
import ast
import re
from collections import Counter
from pathlib import Path

from spendguard.store.spend_search import ledger_read
from spendguard.store.call_corpus import call_corpus_accessors

TIME_BINDING_INVENTORY = {
    "read_intent_day_token_costs": 1, "read_represented_call_cell": 1,
    "_read_incomplete_settlement_totals": 1, "read_intent_routing_calls": 1,
    "read_intent_day_model_billed_split": 1, "read_filtered_ledger_count": 1,
    "stream_decision_aggregate_records": 1, "read_recent_calls": 1,
    "read_spend_aggregates": 1, "read_advisor_evidence": 1,
    "read_cost_integrity_buckets": 1, "read_receipt_lane_activity": 1,
    "read_receipt_truncation_groups": 1, "read_call_intent_cost": 1,
    "read_call_lane_outcomes": 1, "read_call_metered_intents": 1,
    "count_recent_call_tests": 1, "read_lane_subscription_calls": 1,
    "read_lane_fallback_costs": 1, "read_prompt_lint_evidence": 1,
    "_route_realized_where_clause": 2, "read_realized_call_rates": 1,
    "read_calibration_calls": 1, "read_calibration_actuals": 2,
    "read_cc_attribution_evidence": 2, "read_cc_compaction_scan": 1,
    "read_cc_conversation_turns": 1, "lane_failure_visibility_lines": 1,
    "check_family_intent_settlements": 1, "query_intent_spend_total": 1,
    "_receipt_est_records": 1, "_batch_intents": 1,
}
TIME_COMPARISON_PATTERN = re.compile(
    r"(?:(?:\b(?:ts|day|occurred_at|adopted_ts)|COALESCE\s*\(\s*(?:ts|day|occurred_at|adopted_ts)\s*,\s*''\s*\))\s*(?:(?:>=|<=|>|<|=)\s*\?|BETWEEN\s+\?)"
    r"|\?\s*(?:>=|<=|>|<|=)\s*\b(?:ts|day|occurred_at|adopted_ts)\b)", re.IGNORECASE)
TIME_COMPARISON_INVENTORY = {
    "_read_incomplete_settlement_totals": 1, "read_intent_day_token_costs": 1,
    "read_intent_routing_calls": 1, "read_intent_day_model_billed_split": 1,
    "stream_decision_aggregate_records": 1, "read_call_intent_cost": 1,
    "read_call_metered_intents": 1, "count_recent_call_tests": 1,
    "read_lane_subscription_calls": 1, "read_lane_fallback_costs": 1,
    "_route_realized_where_clause": 2, "read_represented_call_cell": 1,
    "read_calibration_calls": 1, "read_calibration_actuals": 2,
    "read_cc_attribution_evidence": 2, "read_cc_conversation_turns": 1,
    "lane_failure_visibility_lines": 1, "check_family_intent_settlements": 1,
    "query_intent_spend_total": 1, "_receipt_est_records": 1, "_batch_intents": 1,
}
DYNAMIC_SQL_INVENTORY = {
    "read_intent_day_token_costs": 1, "read_intent_routing_calls": 1,
    "read_intent_day_model_billed_split": 1, "read_filtered_ledger_count": 2,
    "read_spend_events": 2, "read_recent_calls": 2, "read_spend_aggregates": 1,
    "read_call_output_means": 1, "read_call_lane_outcomes": 1,
    "read_prompt_lint_evidence": 1, "read_delegate_overage_evidence": 1,
    "query_intent_spend_total": 1, "pull_insights": 1, "_receipt_est_records": 1,
    "_git_commits": 1, "cmd": 1,
}
SQL_PARAMETER_ARGUMENTS = {
    "_consumer_read_rows": 2, "LedgerReadRequest": 3, "LedgerSQLReadRequest": 1,
    "_read_complete_grouped_report": 1, "execute": 1,
}
SPENDGUARD_SOURCE_ROOT = Path(ledger_read.__file__).parents[2]
TIME_BINDING_MODULES = (Path(ledger_read.__file__), Path(call_corpus_accessors.__file__),
                        SPENDGUARD_SOURCE_ROOT / "egress/saas.py",
                        SPENDGUARD_SOURCE_ROOT / "analyze/spend_reporting/receipt_tally.py",
                        SPENDGUARD_SOURCE_ROOT / "interface/mcp_server.py",
                        SPENDGUARD_SOURCE_ROOT / "analyze/reconciliation/workdone.py")


def ledger_bound_reaches_sql_parameters(function, boundary):
    """Trace a bound value through assignments and list additions to SQL parameters."""
    tainted = set()

    def contains_bound(node):
        return any(part is boundary or (isinstance(part, ast.Name) and isinstance(part.ctx, ast.Load)
                   and part.id in tainted) for part in ast.walk(node))

    changed = True
    while changed:
        before = len(tainted)
        for node in ast.walk(function):
            if isinstance(node, ast.Assign) and contains_bound(node.value):
                for target in node.targets:
                    tainted.update(part.id for part in ast.walk(target) if isinstance(part, ast.Name))
            if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and contains_bound(node.value):
                tainted.add(node.target.id)
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"append", "extend"} and isinstance(node.func.value, ast.Name)
                    and any(contains_bound(argument) for argument in node.args)):
                tainted.add(node.func.value.id)
        changed = len(tainted) != before
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            position = SQL_PARAMETER_ARGUMENTS.get(name)
            if position is not None:
                if len(node.args) > position and contains_bound(node.args[position]):
                    return True
                if any(keyword.arg == "parameters" and contains_bound(keyword.value) for keyword in node.keywords):
                    return True
        if (function.name == "_route_realized_where_clause" and isinstance(node, ast.Return)
                and node.value is not None and contains_bound(node.value)):
            return True
    return False


def inspect_ledger_time_binding_sites(trees):
    """Count boundary calls inside each inventoried SQL-building function."""
    actual = Counter()
    for tree in trees:
        for function in tree.body:
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                parents = {child: parent for parent in ast.walk(function) for child in ast.iter_child_nodes(parent)}
                for node in ast.walk(function):
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                            and node.func.id == "bind_ledger_time_bound" and function.name in TIME_BINDING_INVENTORY):
                        if isinstance(parents[node], ast.Expr) or not ledger_bound_reaches_sql_parameters(function, node):
                            return False
                        actual[function.name] += 1
    comparisons = Counter()
    dynamic = Counter()
    for tree in trees:
        for function in tree.body:
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(function):
                    if isinstance(node, ast.JoinedStr) and "?" in ast.unparse(node):
                        dynamic[function.name] += 1
                    if isinstance(node, ast.Constant) and isinstance(node.value, str):
                        comparisons[function.name] += len(TIME_COMPARISON_PATTERN.findall(node.value))
                if comparisons[function.name] == 0:
                    del comparisons[function.name]
    return (actual == Counter(TIME_BINDING_INVENTORY) and comparisons == Counter(TIME_COMPARISON_INVENTORY)
            and dynamic == Counter(DYNAMIC_SQL_INVENTORY))


def diagnose_ledger_time_binding_sites(trees, paths):
    """Locate changed SQL comparisons and bindings in the owned modules."""
    problems = []
    for tree, path in zip(trees, paths, strict=True):
        for function in tree.body:
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            nodes = list(ast.walk(function))
            comparisons = [node for node in nodes if isinstance(node, ast.Constant)
                           and isinstance(node.value, str) and TIME_COMPARISON_PATTERN.search(node.value)]
            comparison_count = sum(len(TIME_COMPARISON_PATTERN.findall(node.value)) for node in comparisons)
            bindings = [node for node in nodes if isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name) and node.func.id == "bind_ledger_time_bound"]
            if comparison_count != TIME_COMPARISON_INVENTORY.get(function.name, 0):
                problems.extend(f"{path}:{node.lineno}: unreviewed time comparison" for node in comparisons)
            if function.name in TIME_BINDING_INVENTORY and (
                    len(bindings) != TIME_BINDING_INVENTORY[function.name]
                    or any(not ledger_bound_reaches_sql_parameters(function, node) for node in bindings)):
                locations = comparisons or [function]
                problems.extend(f"{path}:{node.lineno}: missing or detached normalized time binding" for node in locations)
    return problems


def test_ledger_time_binding_structure():
    trees = [ast.parse(path.read_text()) for path in TIME_BINDING_MODULES]
    assert inspect_ledger_time_binding_sites(trees), "\n".join(diagnose_ledger_time_binding_sites(trees, TIME_BINDING_MODULES)) or "dynamic SQL inventory changed"
    mutations = 0
    for tree in trees:
        for function in tree.body:
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(function):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == "bind_ledger_time_bound" and function.name in TIME_BINDING_INVENTORY):
                    node.func.id = "unbound_time_parameter"
                    assert not inspect_ledger_time_binding_sites(trees), function.name
                    node.func.id = "bind_ledger_time_bound"
                    mutations += 1
    assert mutations == sum(TIME_BINDING_INVENTORY.values())
    for predicate in ("ts >= ?", "? <= ts", "ts BETWEEN ? AND ?", "COALESCE(ts,'') >= ?"):
        added_comparison = ast.parse(f"def introduced_comparison():\n    return {predicate!r}\n").body[0]
        trees[0].body.append(added_comparison)
        assert not inspect_ledger_time_binding_sites(trees), predicate
        assert any(f":{added_comparison.body[0].lineno}:" in item for item in diagnose_ledger_time_binding_sites(trees, TIME_BINDING_MODULES)), predicate
        trees[0].body.pop()
    dynamic_comparison = ast.parse("def introduced_dynamic(column, operator):\n    return f'{column}{operator}?'\n").body[0]
    trees[0].body.append(dynamic_comparison)
    assert not inspect_ledger_time_binding_sites(trees)
    trees[0].body.pop()
    detached = ast.parse("def detached_boundary():\n    unused = bind_ledger_time_bound(value)\n").body[0].body[0]
    inventoried = next(node for node in trees[0].body if isinstance(node, ast.FunctionDef) and node.name == "read_recent_calls")
    original_call = next(node for node in ast.walk(inventoried) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "bind_ledger_time_bound")
    original_call.func.id = "unbound_time_parameter"
    inventoried.body.append(detached)
    assert not inspect_ledger_time_binding_sites(trees)
    inventoried.body.pop()
    original_call.func.id = "bind_ledger_time_bound"
    mixed = next(node for node in trees[0].body if isinstance(node, ast.FunctionDef) and node.name == "read_calibration_actuals")
    bound_calls = [node for node in ast.walk(mixed) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "bind_ledger_time_bound"]
    for bound_call in bound_calls:
        original_name = bound_call.func.id
        bound_call.func.id = "raw_time_parameter"
        assert not inspect_ledger_time_binding_sites(trees)
        assert diagnose_ledger_time_binding_sites(trees, TIME_BINDING_MODULES)
        bound_call.func.id = original_name
    print(f"ledger time binding structure passed; {mutations} boundary mutations rejected; mixed-bound replacements rejected")



if __name__ == "__main__":
    test_ledger_time_binding_structure()
