"""Guard ledger read-boundary modules only; no claim is made about other modules.

Inventories comparisons, including reversed operands and BETWEEN, and traces
bound calls to SQL parameters. It does not prove individual placeholder-to-bound
association or operator compatibility. Dynamic SQL sites are inventoried.
The additional inventory only recognizes its named time-column conventions; it
can miss unconventional column names and comparisons assembled from fragments.
The push guard checks the named wrapper and its direct assignment, not arbitrary
interprocedural data flow or aliasing.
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
    "read_intent_day_token_costs": 0, "read_represented_call_cell": 1,
    "_read_incomplete_settlement_totals": 1, "read_intent_routing_calls": 0,
    "read_intent_day_model_billed_split": 0, "read_filtered_ledger_count": 0,
    "stream_decision_aggregate_records": 1, "read_recent_calls": 1,
    "read_spend_aggregates": 1, "read_advisor_evidence": 1,
    "read_cost_integrity_buckets": 0, "read_receipt_lane_activity": 0,
    "read_receipt_truncation_groups": 0, "read_call_intent_cost": 0,
    "read_call_lane_outcomes": 0, "read_call_metered_intents": 0,
    "count_recent_call_tests": 0, "read_lane_subscription_calls": 0,
    "read_lane_fallback_costs": 0, "read_prompt_lint_evidence": 0,
    "_route_realized_where_clause": 0, "read_realized_call_rates": 0,
    "read_calibration_calls": 0, "read_calibration_actuals": 0,
    "read_cc_attribution_evidence": 2, "read_cc_compaction_scan": 1,
    "read_cc_conversation_turns": 1, "_read_lane_refusal_decisions": 1,
    "query_intent_spend_total": 0,
    "_batch_intents": 1,
    "_receipt_est_day_aggregate": 0, "_receipt_activity_day_aggregate": 0,
    "receipt_est_rollup_day_mismatch": 1, "_rebuild_receipt_est_rollup_day": 1,
    "read_receipt_est_rollup": 8, "read_receipt_activity_rollup": 6,
    "daily_projection_is_ready": 3, "_push_rollup_day_aggregate": 0,
    "_receipt_scope_has_no_closed_days": 1, "receipt_closed_days_ready": 1,
    "push_rollup_day_mismatch": 1, "_push_rollup_rebuild_day": 1,
    "maintain_daily_projection": 2, "read_push_rollup": 4,
    "recompute_rollup_day": 1, "_apply_spend_daily_memo": 1,
    "_retry_stale_daily_memo": 1,
    "read_daily_rollup_category": 2, "_read_verified_daily_category": 7,
    "_next_rollup_audit_day": 4, "_persist_rollup_audit_progress": 1,
    "rebuild_dirty_daily_rollup_days": 2, "summarize_closed_day_projection_frontiers": 2,
    "first_closed_day_projection_frontier": 2,
}
TIME_COMPARISON_PATTERN = re.compile(
    r"(?:(?:\b(?:ts|day|occurred_at|adopted_ts)|COALESCE\s*\(\s*(?:ts|day|occurred_at|adopted_ts)\s*,\s*''\s*\))\s*(?:(?:>=|<=|>|<|=)\s*\?|BETWEEN\s+\?)"
    r"|\?\s*(?:>=|<=|>|<|=)\s*\b(?:ts|day|occurred_at|adopted_ts)\b)", re.IGNORECASE)
TIME_COMPARISON_INVENTORY = {
    "_read_incomplete_settlement_totals": 0, "read_intent_day_token_costs": 0,
    "read_intent_routing_calls": 0, "read_intent_day_model_billed_split": 0,
    "stream_decision_aggregate_records": 1, "read_call_intent_cost": 0,
    "read_call_metered_intents": 0, "count_recent_call_tests": 0,
    "read_lane_subscription_calls": 0, "read_lane_fallback_costs": 0,
    "_route_realized_where_clause": 0, "read_represented_call_cell": 1,
    "read_calibration_calls": 0, "read_calibration_actuals": 0,
    "read_cc_attribution_evidence": 2, "read_cc_conversation_turns": 1,
    "_read_lane_refusal_decisions": 1,
    "query_intent_spend_total": 0, "_batch_intents": 1,
    "_receipt_est_day_aggregate": 1, "_receipt_activity_day_aggregate": 1,
    "receipt_est_rollup_day_mismatch": 2, "_rebuild_receipt_est_rollup_day": 3,
    "read_receipt_est_rollup": 9, "read_receipt_activity_rollup": 7,
    "daily_projection_is_ready": 1, "_push_rollup_day_aggregate": 1,
    "_receipt_scope_has_no_closed_days": 1, "receipt_closed_days_ready": 1,
    "push_rollup_day_mismatch": 1, "_push_rollup_rebuild_day": 2,
    "maintain_daily_projection": 1, "read_push_rollup": 4,
    "recompute_rollup_day": 1, "_apply_spend_daily_memo": 3,
    "_retry_stale_daily_memo": 4,
    "read_daily_rollup_category": 6, "_read_verified_daily_category": 4,
    "_next_rollup_audit_day": 4, "_persist_rollup_audit_progress": 1,
    "rebuild_dirty_daily_rollup_days": 3, "summarize_closed_day_projection_frontiers": 1,
    "first_closed_day_projection_frontier": 1,
}
DYNAMIC_SQL_INVENTORY = {
    "read_intent_day_token_costs": 1, "read_intent_routing_calls": 1,
    "read_intent_day_model_billed_split": 1, "read_filtered_ledger_count": 1,
    "read_spend_events": 2, "read_recent_calls": 1, "read_spend_aggregates": 1,
    "read_gate_eval_history": 1,
    "read_call_output_means": 1, "read_call_lane_outcomes": 0,
    "read_prompt_lint_evidence": 0, "read_delegate_overage_evidence": 1,
    "lane_failure_visibility_lines": 1,
    "query_intent_spend_total": 0, "pull_insights": 1,
    "_receipt_est_day_aggregate": 1, "_receipt_activity_day_aggregate": 1,
    "receipt_est_rollup_day_mismatch": 2, "_rebuild_receipt_est_rollup_day": 3,
    "read_receipt_est_rollup": 3, "read_receipt_activity_rollup": 3,
    "daily_projection_is_ready": 2, "_push_rollup_day_aggregate": 1,
    "push_rollup_day_mismatch": 1, "_push_rollup_rebuild_day": 2,
    "maintain_daily_projection": 5, "read_push_rollup": 2,
    "converge_rollup_dirty_trigger_schema": 1, "mark_rollup_day_dirty": 1,
    "recompute_rollup_day": 1, "_apply_spend_daily_memo": 6,
    "_retry_stale_daily_memo": 2,
    "read_daily_rollup_category": 2, "_read_verified_daily_category": 3,
    "_next_rollup_audit_day": 3, "_persist_rollup_audit_progress": 3,
    "rebuild_dirty_daily_rollup_days": 5, "summarize_closed_day_projection_frontiers": 2,
    "first_closed_day_projection_frontier": 2,
    "_git_commits": 1, "cmd": 1,
}
SQL_PARAMETER_ARGUMENTS = {
    "_consumer_read_rows": 2, "LedgerReadRequest": 3, "LedgerSQLReadRequest": 1,
    "_read_complete_grouped_report": 1, "execute": 1, "read_receipt_settlement_rollup": 1,
}
SPENDGUARD_SOURCE_ROOT = Path(ledger_read.__file__).parents[2]
TIME_BINDING_MODULES = (Path(ledger_read.__file__), Path(call_corpus_accessors.__file__),
                        SPENDGUARD_SOURCE_ROOT / "egress/saas.py",
                        SPENDGUARD_SOURCE_ROOT / "analyze/spend_reporting/receipt_tally.py",
                        SPENDGUARD_SOURCE_ROOT / "store/money_ledger/ledger_receipt_est_rollup.py",
                        SPENDGUARD_SOURCE_ROOT / "store/money_ledger/ledger_daily_rollup.py",
                        SPENDGUARD_SOURCE_ROOT / "store/money_ledger/ledger_push_rollup.py",
                        SPENDGUARD_SOURCE_ROOT / "interface/mcp_server.py",
                        SPENDGUARD_SOURCE_ROOT / "analyze/reconciliation/workdone.py")

# These sites include internally generated clocks and a numeric epoch column.
# Each exemption names a comparison and why its bound is outside this contract.
ADDITIONAL_TIME_MODULES = tuple(SPENDGUARD_SOURCE_ROOT / path for path in (
    "analyze/cost_estimation/calibrate.py", "manage/token_operations/lane_queue.py",
    "analyze/measurement/guard.py", "egress/signal.py",
    "manage/token_operations/delegate_jobs.py"))
ADDITIONAL_TIME_BINDINGS = {
    "_in_ratio_obs": 1, "reclaim_expired_leases": 3,
    "by_dims_guarded": 1, "saved_since": 1, "decisions_since": 1, "decisions_summary": 1,
    "build_signals": 1, "maintain_delegate_job_lifecycle": 5,
}
ADDITIONAL_TIME_NORMALIZATIONS = {name: 1 for name in ADDITIONAL_TIME_BINDINGS}
ADDITIONAL_TIME_NORMALIZATIONS["reclaim_expired_leases"] = 2
ADDITIONAL_TIME_NORMALIZATIONS["maintain_delegate_job_lifecycle"] = 5
ADDITIONAL_TIME_EXEMPTIONS = {
    ("_fill_obs", "ts"): (1, "gate_calls.ts is epoch seconds, not ledger timestamp text"),
    ("lease", "deadline_ts"): (1, "clock is generated inside the function"),
    ("lease", "defer_until"): (1, "clock is generated inside the function"),
    ("admit_queue_owned_row", "lease_until"): (1, "clock is generated inside the function"),
    ("admit_queue_offload_rows", "lease_until"): (1, "clock is generated inside the function"),
    ("queue_depth", "defer_until"): (1, "clock is generated inside the function"),
    ("purge", "lease_until"): (1, "clock is generated inside the function"),
    ("purge", "deadline_ts"): (1, "clock is generated inside the function"),
    ("purge", "created_ts"): (1, "cutoff is generated inside the function"),
    ("purge", "terminal_ts,created_ts"): (1, "cutoff is generated inside the function"),
    ("queue_management_plan", "lease_until"): (2, "clock is generated inside the function"),
    ("queue_management_plan", "deadline_ts"): (1, "clock is generated inside the function"),
    ("queue_management_plan", "created_ts"): (1, "cutoff is generated inside the function"),
    ("queue_management_plan", "terminal_ts,created_ts"): (1, "cutoff is generated inside the function"),
    ("queue_management_plan", "defer_until"): (1, "clock is generated inside the function"),
    ("prune_delegate_jobs", "updated_ts"): (1, "cutoff uses the internally generated UTC clock"),
    ("reap_terminal_codex_sessions", "updated_ts"): (2, "separate session-reaper clock is outside this contract"),
}
ADDITIONAL_TIME_COMPARISONS = {
    ("_in_ratio_obs", "ts"): 1,
    ("reclaim_expired_leases", "lease_until"): 3,
    ("DECISIONS_SINCE_ROWID_CTE_SQL", "day"): 1,
    ("by_dims_guarded", "day"): 1, ("saved_since", "day"): 1, ("decisions_since", "day"): 1,
    ("build_signals", "ts"): 1, ("maintain_delegate_job_lifecycle", "updated_ts"): 4,
    **{site: count for site, (count, _reason) in ADDITIONAL_TIME_EXEMPTIONS.items()},
}
ADDITIONAL_TIME_PATTERN = re.compile(
    r"(?:(?:COALESCE\s*\(\s*(?P<coalesce>terminal_ts\s*,\s*created_ts|ts\s*,\s*'')\s*\)"
    r"|\b(?P<column>\w*(?:_ts|_until|_at|_time|_date|_day)|ts|day|timestamp|datetime))\s*(?:>=|<=|>|<|=|\bBETWEEN\b)"
    r"|\?\s*(?:>=|<=|>|<|=)\s*\b(?P<reversed>\w*(?:_ts|_until|_at|_time|_date|_day)|ts|day|timestamp|datetime)\b)", re.IGNORECASE)
ADDITIONAL_DYNAMIC_SQL = {
    "_backfill_cost_prediction_nano_columns": 1, "queue_row_status": 1,
    "_archive_then_delete_queue_pass": 1, "_archive_then_retire_stale_queue_pass": 1,
    "_backfill_savings_nano_columns": 1, "DECISIONS_SUMMARY_INTENT_SQL": 1,
    "DECISIONS_SUMMARY_INTENT_SINCE_SQL": 1,
    "maintain_delegate_job_lifecycle": 2, "prune_delegate_jobs": 1,
    "reap_terminal_codex_sessions": 1,
}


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
                problems.extend(f"{path}:{node.lineno}: {function.name}: unreviewed time comparison" for node in comparisons)
            if function.name in TIME_BINDING_INVENTORY and (
                    len(bindings) != TIME_BINDING_INVENTORY[function.name]
                    or any(not ledger_bound_reaches_sql_parameters(function, node) for node in bindings)):
                locations = comparisons or [function]
                problems.extend(f"{path}:{node.lineno}: {function.name}: missing or detached normalized time binding" for node in locations)
    return problems


def delegate_orphan_bound_reaches_comparison(owner, node):
    """Check the lifecycle's Python orphan comparison uses its bound assignment."""
    if owner.name != "maintain_delegate_job_lifecycle":
        return False
    assignment = next((parent for parent in ast.walk(owner)
                       if isinstance(parent, ast.Assign) and parent.value is node
                       and len(parent.targets) == 1 and isinstance(parent.targets[0], ast.Name)
                       and parent.targets[0].id == "orphan_cutoff"), None)
    return assignment is not None and any(
        isinstance(part, ast.Compare) and any(isinstance(operand, ast.Name) and operand.id == "orphan_cutoff"
                                               for operand in part.comparators)
        for part in ast.walk(owner))


def inspect_additional_ledger_time_sites(trees, paths):
    """Inventory all compared clock columns, including module SQL and nested functions."""
    comparisons, bindings, normalizations, dynamic = Counter(), Counter(), Counter(), Counter()
    problems = []
    for tree, path in zip(trees, paths, strict=True):
        for owner in tree.body:
            if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = owner.name
            elif isinstance(owner, ast.Assign) and len(owner.targets) == 1 and isinstance(owner.targets[0], ast.Name):
                name = owner.targets[0].id
            else:
                continue
            assembled_updates = []
            assembled_fragments = set()
            for query in ast.walk(owner):
                if (not isinstance(query, ast.Call) or not isinstance(query.func, ast.Attribute)
                        or query.func.attr != "execute" or not query.args
                        or not isinstance(query.args[0], ast.BinOp)):
                    continue
                fragments = sorted((part for part in ast.walk(query.args[0])
                                    if isinstance(part, ast.Constant) and isinstance(part.value, str)),
                                   key=lambda part: (part.lineno, part.col_offset))
                statement = "".join(part.value for part in fragments)
                if statement.lstrip().upper().startswith("UPDATE ") and " SET " in statement.upper():
                    assembled_updates.append(statement)
                    assembled_fragments.update(id(part) for part in fragments)
            for statement in assembled_updates:
                sql = statement.upper()
                outer_where = next((where.start() for where in re.finditer(r"\bWHERE\b", sql)
                                    if sql[:where.start()].count("(") == sql[:where.start()].count(")")), len(sql))
                for match in ADDITIONAL_TIME_PATTERN.finditer(statement):
                    if match.start() < outer_where:
                        continue
                    column = (match.group("column") or match.group("coalesce") or match.group("reversed")).replace(" ", "")
                    if column.lower().startswith("ts,"):
                        column = "ts"
                    comparisons[name, column] += 1
            for node in ast.walk(owner):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if id(node) in assembled_fragments:
                        continue
                    for match in ADDITIONAL_TIME_PATTERN.finditer(node.value):
                        # SET assignments are writes, not time predicates.
                        sql = node.value.upper()
                        if sql.lstrip().startswith("UPDATE "):
                            outer_where = next((where.start() for where in re.finditer(r"\bWHERE\b", sql)
                                                if sql[:where.start()].count("(") == sql[:where.start()].count(")")), len(sql))
                            if match.start() < outer_where:
                                continue
                        column = (match.group("column") or match.group("coalesce") or match.group("reversed")).replace(" ", "")
                        if column.lower().startswith("ts,"):
                            column = "ts"
                        comparisons[name, column] += 1
                if isinstance(node, ast.JoinedStr) and "?" in ast.unparse(node):
                    dynamic[name] += 1
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == "bind_ledger_time_bound"):
                    bindings[name] += 1
                    if (not ledger_bound_reaches_sql_parameters(owner, node)
                            and not delegate_orphan_bound_reaches_comparison(owner, node)):
                        problems.append(f"{path}:{node.lineno}: detached normalized time binding in {name}")
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == "normalize_ledger_time_bound"):
                    normalizations[name] += 1
    for site in comparisons.keys() | ADDITIONAL_TIME_COMPARISONS.keys():
        if comparisons[site] != ADDITIONAL_TIME_COMPARISONS.get(site, 0):
            problems.append(f"{site}: unreviewed time comparison count {comparisons[site]} expected {ADDITIONAL_TIME_COMPARISONS.get(site, 0)}")
    for name in bindings.keys() | ADDITIONAL_TIME_BINDINGS.keys():
        if bindings[name] != ADDITIONAL_TIME_BINDINGS.get(name, 0):
            problems.append(f"{name}: missing or detached normalized time binding ({bindings[name]} vs {ADDITIONAL_TIME_BINDINGS.get(name, 0)})")
    for name in normalizations.keys() | ADDITIONAL_TIME_NORMALIZATIONS.keys():
        if normalizations[name] != ADDITIONAL_TIME_NORMALIZATIONS.get(name, 0):
            problems.append(f"{name}: missing time normalization ({normalizations[name]} vs {ADDITIONAL_TIME_NORMALIZATIONS.get(name, 0)})")
    if dynamic != Counter(ADDITIONAL_DYNAMIC_SQL):
        problems.append(f"additional dynamic SQL inventory changed: {dynamic}")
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
                    assert any(function.name in problem for problem in diagnose_ledger_time_binding_sites(trees, TIME_BINDING_MODULES)), function.name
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


def test_additional_ledger_time_binding_structure():
    trees = [ast.parse(path.read_text()) for path in ADDITIONAL_TIME_MODULES]
    problems = inspect_additional_ledger_time_sites(trees, ADDITIONAL_TIME_MODULES)
    assert not problems, "\n".join(problems)
    for tree in trees:
        for owner in tree.body:
            if not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(owner):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "bind_ledger_time_bound":
                    node.func.id = "unbound_time_parameter"
                    assert inspect_additional_ledger_time_sites(trees, ADDITIONAL_TIME_MODULES), owner.name
                    node.func.id = "bind_ledger_time_bound"
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "normalize_ledger_time_bound":
                    node.func.id = "unbound_time_parameter"
                    assert inspect_additional_ledger_time_sites(trees, ADDITIONAL_TIME_MODULES), owner.name
                    node.func.id = "normalize_ledger_time_bound"


def test_push_rollup_derives_guarded_savings_day():
    tree = ast.parse((SPENDGUARD_SOURCE_ROOT / "egress/saas.py").read_text())
    push = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "push_rollup")
    assignments = [node for node in ast.walk(push) if isinstance(node, ast.Assign)
                   and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)
                   and node.value.func.id == "resolve_ledger_bound_utc_calendar_day"
                   and len(node.value.args) >= 1 and isinstance(node.value.args[0], ast.Name)
                   and node.value.args[0].id == "since"]
    assert len(assignments) == 1
    targets = assignments[0].targets
    assert len(targets) == 1 and isinstance(targets[0], ast.Name)
    guarded = [node for node in ast.walk(push) if isinstance(node, ast.Call)
               and isinstance(node.func, ast.Name) and node.func.id == "_guarded_rows"]
    assert len(guarded) == 1
    since_arguments = [keyword.value for keyword in guarded[0].keywords if keyword.arg == "since"]
    assert len(since_arguments) == 1 and isinstance(since_arguments[0], ast.Name)
    assert since_arguments[0].id == targets[0].id, "push_rollup forwards raw since to guarded savings"



if __name__ == "__main__":
    test_ledger_time_binding_structure()
    test_additional_ledger_time_binding_structure()
    test_push_rollup_derives_guarded_savings_day()
