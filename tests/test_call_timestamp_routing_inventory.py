"""Inventory hand-written calls timestamp bounds and disclosure routing."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-call-timestamp-routing-inventory-")
import ast
import copy
import importlib.util
import re
from collections import Counter
from pathlib import Path

_binding_spec = importlib.util.spec_from_file_location(
    "ledger_binding_scope", Path(__file__).with_name("test_ledger_time_binding_structure.py"))
_binding_module = importlib.util.module_from_spec(_binding_spec)
_binding_spec.loader.exec_module(_binding_module)
CALL_TIMESTAMP_BINDING_MODULES = _binding_module.TIME_BINDING_MODULES
CALL_TIMESTAMP_PACKAGE = Path(__file__).resolve().parents[1] / "src" / "spendguard"
CALL_TIMESTAMP_MODULES = tuple(CALL_TIMESTAMP_BINDING_MODULES) + tuple(
    path for path in sorted(CALL_TIMESTAMP_PACKAGE.rglob("*.py"))
    if path not in CALL_TIMESTAMP_BINDING_MODULES)
CALL_TIMESTAMP_BOUNDARY = CALL_TIMESTAMP_MODULES[0].with_name("call_time_boundary.py")
CALL_TIMESTAMP_DISCLOSURE = CALL_TIMESTAMP_MODULES[0].with_name("call_time_disclosure.py")
CALL_TIMESTAMP_IDENTIFIER = r"(?<![\w.])(?:[A-Za-z_]\w*\s*\.\s*)?ts\b"
CALL_TIMESTAMP_OPERATOR = r"(?:>=|<=|<>|!=|==|=|>|<|\bIS\b)"
CALL_TIMESTAMP_PARAMETER = r"(?:\?|[:@$][A-Za-z_]\w*)"
CALL_TIMESTAMP_BOUND_PATTERN = re.compile(
    rf"(?:{CALL_TIMESTAMP_IDENTIFIER}\s*(?:\bBETWEEN\b|{CALL_TIMESTAMP_OPERATOR}\s*"
    rf"(?:{CALL_TIMESTAMP_PARAMETER}|(?:datetime|date|julianday|strftime)\s*\(|__INTERPOLATION__))"
    rf"|{CALL_TIMESTAMP_PARAMETER}\s*{CALL_TIMESTAMP_OPERATOR}\s*{CALL_TIMESTAMP_IDENTIFIER})", re.I)
CALL_TIMESTAMP_INTERPOLATED_COLUMN = re.compile(
    rf"__INTERPOLATION__\s*{CALL_TIMESTAMP_OPERATOR}\s*{CALL_TIMESTAMP_PARAMETER}", re.I)
CALL_TIMESTAMP_SQL_TOKENS = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|(?:>=|<=|<>|!=|==|\|\|)|[A-Za-z_]\w*|\d+|[^\s]", re.I)
CALL_TIMESTAMP_SQL_COMPARISONS = frozenset((">=", ">", "<=", "<", "=", "==", "!=", "<>",
                                             "between", "is", "in", "like", "glob"))
CALL_TIMESTAMP_SQL_SEPARATORS = frozenset(("where", "and", "or", "on", "when", "then", "having",
                                          "select", "from", "order", "group", "limit", "set", "values", ",", ";"))


def call_timestamp_comparison_operands(sql, sql_context=False):
    """Locate fixed-grammar SQL comparisons with a timestamp in either operand."""
    tokens = [token.lower() for token in CALL_TIMESTAMP_SQL_TOKENS.findall(sql)]
    if not set(tokens) & {"select", "where", "join", "update", "delete"}:
        expression_start = (tokens and (tokens[0] in {"ts", "(", "?"}
                            or len(tokens) > 1 and tokens[1] in {"(", "."}))
        if not sql_context or not expression_start:
            return False
    for index, token in enumerate(tokens):
        if token not in CALL_TIMESTAMP_SQL_COMPARISONS:
            continue
        for step in (-1, 1):
            depth = 0
            cursor = index + step
            while 0 <= cursor < len(tokens):
                current = tokens[cursor]
                if current == (')' if step < 0 else '('):
                    depth += 1
                elif current == ('(' if step < 0 else ')'):
                    if depth == 0:
                        break
                    depth -= 1
                elif depth == 0 and (current in CALL_TIMESTAMP_SQL_SEPARATORS
                                     or current in CALL_TIMESTAMP_SQL_COMPARISONS):
                    break
                if current == 'ts':
                    return True
                cursor += step
    return False

# Each entry is reviewed evidence, not an allowlist by name alone.
CALL_TIMESTAMP_REVIEW = {
    "ledger_read._ledger_read_time_boundary_predicate": ("NO_DISCLOSURE", "Pure predicate forwarding wrapper."),
    "ledger_read._ledger_read_column_time_predicate": ("NO_DISCLOSURE", "Pure predicate forwarding wrapper."),
    "ledger_read._ledger_read_table_time_predicate": ("NO_DISCLOSURE", "Pure predicate forwarding wrapper."),
    "ledger_read._ledger_read_optional_call_time_predicate": ("NO_DISCLOSURE", "Pure predicate forwarding wrapper."),
    "ledger_read._ledger_read_nullable_call_time_predicate": ("NO_DISCLOSURE", "Pure predicate forwarding wrapper."),
    "ledger_read._route_realized_where_clause": ("NO_DISCLOSURE", "Builds SQL only; the reader attaches disclosure."),
    "ledger_read._read_lane_window_with_disclosure.build_lane_window_request": ("NO_DISCLOSURE", "Builds the request and probes its snapshot; its enclosing reader attaches the disclosure."),
    "ledger_read._read_lane_refusal_decisions": ("OTHER_TABLE", "decisions"),
    "workdone._batch_intents": ("OTHER_TABLE", "call_io"),
    "ledger_read.read_advisor_evidence": ("DAY_GRANULAR", "Bounds the UTC day substring."),
    "ledger_read.stream_advisor_evidence": ("DAY_GRANULAR", "ledger_read.read_advisor_evidence"),
    "ledger_read.read_call_output_means": ("OTHER_COLUMN", "column"),
    "calls._backfill_call_observation_nano_columns": ("OTHER_COLUMN", "nano_column"),
    "calibrate._fill_obs.grab": ("OTHER_TABLE", "gate_calls"),
    "calibrate._in_ratio_obs": ("OTHER_TABLE", "cost_predictions"),
    "reliability._classify_remediation": ("OTHER_TABLE", "lane_remediation"),
    "reliability.note_lane_down": ("OTHER_TABLE", "lane_remediation"),
    "health_read_only._read_health_red_rows.fetch_requested_health_red_rows": ("OTHER_TABLE", "lane_health"),
    "health_read_only._read_stale_healthy_snapshot": ("OTHER_TABLE", "lane_health"),
    "reliability.metered_key_ok": ("OTHER_TABLE", "lane_health"),
    "bulkgate.truncated_recently": ("OTHER_TABLE", "gate_calls"),
    "content_retention._purge_expired_content_rows": ("OTHER_TABLE", "call_content"),
    "call_time_disclosure.build_call_time_disclosure": ("EQUALITY_PROBE", "Exact-day count uses equality."),
    "call_time_boundary.ledger_column_time_predicate": ("NO_DISCLOSURE", "Pure predicate builder."),
    "call_time_boundary.ledger_table_time_predicate": ("NO_DISCLOSURE", "Pure predicate builder."),
    "call_time_boundary.ledger_optional_call_time_predicate": ("NO_DISCLOSURE", "Pure predicate builder."),
    "call_time_boundary.ledger_nullable_call_time_predicate": ("NO_DISCLOSURE", "Pure predicate builder."),
    "ledger_receipt_settlement_rollup._rebuild_receipt_settlement_day": ("INTERNAL", "maintain_receipt_settlement_rollup"),
    "ledger_receipt_settlement_rollup.read_receipt_settlement_rollup": ("INTERNAL", "ledger_read._read_incomplete_settlement_totals"),
    "ledger_receipt_settlement_rollup.read_receipt_settlement_rollup_by_project": ("DISCLOSED", "Grouped reads attach the same since-bound disclosure as the project reader."),
}


def call_timestamp_function_scopes(tree, module):
    scopes = {}
    def visit_call_timestamp_scope(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qualified = prefix + "." + child.name
                if not isinstance(child, ast.ClassDef):
                    scopes[qualified] = child
                visit_call_timestamp_scope(child, qualified)
            else:
                visit_call_timestamp_scope(child, prefix)
    visit_call_timestamp_scope(tree, module)
    return scopes


def call_timestamp_owned_nodes(function):
    pending = list(function.body)
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            pending.extend(ast.iter_child_nodes(node))


def call_timestamp_strings(function, tree):
    nodes = list(call_timestamp_owned_nodes(function))
    names = {node.id for node in nodes if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    constants = []
    for statement in tree.body:
        if isinstance(statement, (ast.Assign, ast.AnnAssign)):
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            if any(isinstance(target, ast.Name) and target.id in names for target in targets):
                constants.extend(ast.walk(statement.value))
    strings = [node.value for node in nodes + constants if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    literal_names = {target.id: statement.value.value for statement in tree.body
                     if isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Constant)
                     and isinstance(statement.value.value, str) for target in statement.targets if isinstance(target, ast.Name)}
    for node in nodes + constants:
        if isinstance(node, ast.JoinedStr):
            strings.append("".join(value.value if isinstance(value, ast.Constant) and isinstance(value.value, str)
                                   else literal_names[value.value.id] if isinstance(value, ast.FormattedValue)
                                   and isinstance(value.value, ast.Name) and value.value.id in literal_names
                                   else "__INTERPOLATION__" for value in node.values))
    return strings


def call_timestamp_calls(function):
    calls = set()
    for node in call_timestamp_owned_nodes(function):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                calls.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                calls.add(node.func.attr)
            elif (isinstance(node.func, ast.Call) and isinstance(node.func.func, ast.Name)
                  and node.func.func.id == "__getattr__" and node.func.args
                  and isinstance(node.func.args[0], ast.Constant)):
                calls.add(node.func.args[0].value)
    return calls


def call_timestamp_symbol_sets(ledger_tree, boundary_tree, disclosure_tree, accessor_tree, scope_cache):
    predicates = {node.name for node in boundary_tree.body if isinstance(node, ast.FunctionDef)
                  and node.name.endswith("_predicate")}
    disclosure = {node.name for node in disclosure_tree.body
                  if isinstance(node, (ast.FunctionDef, ast.ClassDef))
                  and (node.name.startswith("attach_") or node.name == "CallTimeDisclosedIterator")}
    ledger_scopes = call_timestamp_reused_module_scopes(ledger_tree, "ledger_read", scope_cache)
    # Only direct forwarding wrappers become predicate aliases, not readers.
    for qualified, (function, _) in ledger_scopes.items():
        imports = {alias.asname or alias.name for node in ast.walk(function)
                   if isinstance(node, ast.ImportFrom) and node.module == "call_time_boundary"
                   for alias in node.names if alias.name in predicates}
        if imports & call_timestamp_calls(function):
            predicates.add(qualified.rsplit(".", 1)[-1])
    for node in ledger_tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name) and node.value.id in predicates:
            predicates.update(target.id for target in node.targets if isinstance(target, ast.Name))
    # Discover disclosure helpers by their call graph within ledger_read.
    changed = True
    while changed:
        before = len(disclosure)
        for qualified, (function, _) in ledger_scopes.items():
            imported = {alias.asname or alias.name for node in ast.walk(function)
                        if isinstance(node, ast.ImportFrom) and node.module == "call_time_disclosure"
                        for alias in node.names if alias.name in disclosure}
            if call_timestamp_calls(function) & (disclosure | imported):
                disclosure.add(qualified.rsplit(".", 1)[-1])
        changed = len(disclosure) != before
    # Resolver names and the local variables bound to them come from the accessor AST.
    for function, _ in call_timestamp_reused_module_scopes(accessor_tree, "accessors", scope_cache).values():
        for node in call_timestamp_owned_nodes(function):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name) and node.value.func.id == "__getattr__"
                    and node.value.args and isinstance(node.value.args[0], ast.Constant)):
                resolver = node.value.args[0].value
                if isinstance(resolver, str) and resolver.startswith("resolve_") and resolver.removeprefix("resolve_") in predicates:
                    predicates.update(target.id for target in node.targets if isinstance(target, ast.Name))
        for node in call_timestamp_owned_nodes(function):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "__getattr__"
                    and node.args and isinstance(node.args[0], ast.Constant)):
                resolver = node.args[0].value
                if isinstance(resolver, str) and resolver.startswith("resolve_") and ("_" + resolver.removeprefix("resolve_")) in disclosure:
                    disclosure.add(resolver)
    return predicates, disclosure


def call_timestamp_sql_tables(strings):
    # SQL lexical tokenization: punctuation separates identifiers; no semantic matching.
    words = []
    for string in strings:
        token = ""
        for char in string.lower() + " ":
            if char.isalnum() or char == "_":
                token += char
            elif token:
                words.append(token)
                token = ""
        words.append("")
    return {words[index + 1] for index, word in enumerate(words[:-1])
            if word in {"from", "join", "update"} and words[index + 1]}


def call_timestamp_has_day_bound(strings):
    for string in strings:
        compact = "".join(string.lower().split())
        for expression in ("substr(ts,1,10)", "date(ts)"):
            for suffix in compact.split(expression)[1:]:
                if any(suffix.startswith(operator + "?") for operator in ("<=", ">=", "<", ">", "=")):
                    return True
    return False


def call_timestamp_reused_module_scopes(tree, module, scope_cache):
    key = (tree, module)
    if key not in scope_cache:
        scope_cache[key] = {
            name: (function, tree)
            for name, function in call_timestamp_function_scopes(tree, module).items()
        }
    return scope_cache[key]


def inspect_call_timestamp_inventory(trees, review, facts_cache=None, scope_cache=None):
    if facts_cache is None:
        facts_cache = {}
    if scope_cache is None:
        scope_cache = {}
    predicates, disclosure = call_timestamp_symbol_sets(
        trees[0], trees[CALL_TIMESTAMP_MODULES.index(CALL_TIMESTAMP_BOUNDARY)],
        trees[CALL_TIMESTAMP_MODULES.index(CALL_TIMESTAMP_DISCLOSURE)], trees[1], scope_cache)
    scopes = {}
    module_constants = {}
    for path, tree in zip(CALL_TIMESTAMP_MODULES, trees, strict=True):
        module_constants[tree] = tuple(statement for statement in tree.body
                                       if isinstance(statement, (ast.Assign, ast.AnnAssign)))
        module = (".".join(path.relative_to(CALL_TIMESTAMP_PACKAGE).with_suffix("").parts)
                  if path.stem == "__init__" else path.stem)
        module_scopes = call_timestamp_reused_module_scopes(tree, module, scope_cache)
        assert not scopes.keys() & module_scopes.keys(), f"Duplicate inventory scope in {path}"
        scopes.update(module_scopes)
    problems, counts, matched = [], Counter(), set()
    for name, (function, tree) in scopes.items():
        # Trees are immutable for the lifetime of this cache; mutations copy
        # changed nodes, while unchanged functions and constants retain identity.
        key = (function, module_constants[tree])
        if key not in facts_cache:
            strings = call_timestamp_strings(function, tree)
            tables = call_timestamp_sql_tables(strings)
            references = {node.id for node in call_timestamp_owned_nodes(function) if isinstance(node, ast.Name)}
            relevant = (not tables or "calls" in tables or "__interpolation__" in tables
                        or "LEDGER_CALLS_TABLE" in references)
            bounds = [string for string in strings if CALL_TIMESTAMP_BOUND_PATTERN.search(string)
                      or (relevant and call_timestamp_comparison_operands(
                          string, sql_context="calls" in tables or "LEDGER_CALLS_TABLE" in references))]
            facts_cache[key] = (strings, tables, references, bounds, call_timestamp_calls(function),
                                call_timestamp_has_day_bound(strings))
        strings, tables, references, bounds, calls, day = facts_cache[key]
        tables = set(tables)
        bounds = list(bounds)
        routed = bool(calls & predicates)
        if (not routed and any(CALL_TIMESTAMP_INTERPOLATED_COLUMN.search(string) for string in strings)
                and ("calls" in call_timestamp_sql_tables(strings) or "LEDGER_CALLS_TABLE" in references)):
            bounds.append("interpolated column against calls")
        entry = review.get(name)
        kind, detail = entry if entry else (None, None)
        if bounds:
            counts["bounds"] += 1
            valid = kind in {"OTHER_TABLE", "DYNAMIC", "NAMED_GAP"} and bool(detail)
            if kind == "OTHER_TABLE":
                tables = call_timestamp_sql_tables(strings)
                # The health overlay accepts a literal base table and adds its qualified counterpart.
                tables.update(node.args[1].value for node in call_timestamp_owned_nodes(function)
                              if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                              and node.func.id == "_health_snapshot_overlay" and len(node.args) == 2
                              and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str))
                parent = name.rsplit(".", 1)[0]
                if parent in scopes:
                    parent_function, parent_tree = scopes[parent]
                    tables |= call_timestamp_sql_tables(call_timestamp_strings(parent_function, parent_tree))
                valid = valid and isinstance(detail, str) and detail.lower() in tables and "calls" not in tables
            if kind == "OTHER_COLUMN":
                valid = (isinstance(detail, str) and any(isinstance(node, ast.FormattedValue)
                         and isinstance(node.value, ast.Name) and node.value.id == detail
                         for node in call_timestamp_owned_nodes(function)))
            if kind == "EQUALITY_PROBE":
                assignments = [statement for statement in tree.body if isinstance(statement, ast.Assign)
                               and any(isinstance(target, ast.Name) and target.id == "CALL_TIME_COUNT_SQL"
                                       for target in statement.targets)]
                valid = (bool(detail) and "CALL_TIME_COUNT_SQL" in references and len(assignments) == 1
                         and isinstance(assignments[0].value, ast.JoinedStr)
                         and any(isinstance(value, ast.FormattedValue) and isinstance(value.value, ast.Name)
                                 and value.value.id == "LEDGER_CALLS_TABLE" for value in assignments[0].value.values)
                         and any(isinstance(value, ast.Constant) and isinstance(value.value, str)
                                 and re.search(r"\bts\s*=\s*\?", value.value, re.I)
                                 for value in assignments[0].value.values)
                         and all(not call_timestamp_comparison_operands(re.sub(
                             r"\bts\s*=\s*\?", "exact_day_probe", sql, flags=re.I)) for sql in bounds))
            if kind == "DAY_GRANULAR":
                valid = (bool(calls & disclosure) and all(
                    call_timestamp_has_day_bound([sql]) and not call_timestamp_comparison_operands(
                        re.sub(r"\bsubstr\s*\(\s*ts\s*,\s*1\s*,\s*10\s*\)",
                               "day_column", sql, flags=re.I)) for sql in bounds))
            if kind == "DYNAMIC":
                # Detail is (exact AST branch condition, predicate name); the
                # branch itself must call that discovered predicate.
                valid = (isinstance(detail, tuple) and len(detail) == 2
                         and all(isinstance(item, str) and item for item in detail)
                         and detail[1] in predicates
                         and any(isinstance(node, ast.If) and ast.unparse(node.test) == detail[0]
                                 and any(isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                                         and call.func.id == detail[1]
                                         for statement in node.body for call in ast.walk(statement))
                                 for node in call_timestamp_owned_nodes(function)))
            if kind == "NAMED_GAP":
                references = {node.id for node in call_timestamp_owned_nodes(function) if isinstance(node, ast.Name)}
                valid = (valid and isinstance(detail, str) and
                         ("calls" in call_timestamp_sql_tables(strings) or "LEDGER_CALLS_TABLE" in references))
            if kind == "INTERNAL":
                owner = detail if "." in detail else name.rsplit(".", 1)[0] + "." + detail
                target = scopes.get(owner)
                target_name = name.rsplit(".", 1)[-1]
                valid = bool(target and any(isinstance(node, ast.Name) and node.id == target_name
                                            for node in call_timestamp_owned_nodes(target[0])))
                if owner.startswith("ledger_read."):
                    valid = valid and bool(call_timestamp_calls(target[0]) & disclosure)
            if kind == "DISCLOSED":
                valid = bool(detail and calls & disclosure)
            if valid:
                if kind != "DAY_GRANULAR":
                    counts[kind] += 1
                matched.add(name)
            else:
                problems.append(f"UNREVIEWED {name}: {bounds!r} (entry={entry!r})")
        if routed:
            counts["routed"] += 1
            if calls & disclosure:
                counts["disclosed"] += 1
            elif kind in {"NO_DISCLOSURE", "INTERNAL"} and detail:
                counts["NO_DISCLOSURE"] += 1
                matched.add(name)
            else:
                problems.append(f"UNREVIEWED {name}: routed without disclosure")
        if kind == "DAY_GRANULAR":
            # A stream may forward to the reader that owns the day expression.
            if not day and detail in scopes and detail.rsplit(".", 1)[-1] in calls:
                target, target_tree = scopes[detail]
                day = call_timestamp_has_day_bound(call_timestamp_strings(target, target_tree))
            if day and calls & disclosure:
                counts["DAY_GRANULAR"] += 1
                matched.add(name)
            else:
                problems.append(f"UNREVIEWED {name}: day expression or disclosure missing")
        elif day:
            problems.append(f"UNREVIEWED {name}: unclassified day expression")
    for name in review.keys() - matched:
        problems.append(f"UNREVIEWED {name}: stale or misclassified {review[name]!r}")
    line = (f"modules={len(trees)} functions={len(scopes)} hand-written={counts['bounds']} "
            f"OTHER_TABLE={counts['OTHER_TABLE']} OTHER_COLUMN={counts['OTHER_COLUMN']} EQUALITY_PROBE={counts['EQUALITY_PROBE']} DYNAMIC={counts['DYNAMIC']} NAMED_GAP={counts['NAMED_GAP']} "
            f"routed={counts['routed']} routed-with-disclosure={counts['disclosed']} "
            f"no-disclosure={counts['NO_DISCLOSURE']} day-granular={counts['DAY_GRANULAR']} unreviewed={len(problems)}")
    return problems, line


def test_recent_lane_windows_use_instant_cutoff(tmp_path):
    import datetime
    from spendguard import config
    from spendguard.store.spend_search import ledger_read
    from spendguard.store.spend_search.call_time_disclosure import get_call_time_disclosure
    from test_call_day_start_boundary import seed_boundary_partition_ledger

    path = tmp_path / "lane-window.sqlite"
    seed_boundary_partition_ledger(path)
    connection = config.open_ledger_connection(path)
    now = datetime.datetime.fromisoformat(connection.execute("SELECT datetime('now')").fetchone()[0])
    hours = 24 + (now.hour - 12) % 24
    cutoff = datetime.datetime.fromisoformat(connection.execute("SELECT datetime('now', ?)", (f"-{hours} hours",)).fetchone()[0])
    for index, offset in enumerate((-1, 1)):
        timestamp = (cutoff + datetime.timedelta(hours=offset)).isoformat(timespec="seconds") + "+00:00"
        connection.execute("INSERT INTO calls (id, ts, executor, settlement_complete) VALUES (?, ?, ?, ?)",
                           (f"window-{index}", timestamp, "window-test", 1))
    connection.commit()
    connection.close()
    counts = ledger_read.read_lane_recent_counts(hours, path=path)
    prompts = ledger_read.count_lane_prompts("window-test", hours / 24, path=path)
    assert next(row for row in counts if row["executor"] == "window-test")["n"] == 1
    assert prompts == 1
    assert get_call_time_disclosure(counts).bounds
    assert get_call_time_disclosure(prompts).bounds


def test_call_timestamp_routing_inventory():
    for operator in (">=", ">", "<=", "<", "=", "==", "!=", "<>", "IS"):
        for parameter in ("?", ":bound", "@bound", "$bound"):
            assert CALL_TIMESTAMP_BOUND_PATTERN.search(f"calls.ts\n {operator}\t{parameter}")
            assert CALL_TIMESTAMP_BOUND_PATTERN.search(f"{parameter} {operator} c.ts")
        for sql_function in ("datetime", "date", "julianday", "strftime"):
            assert CALL_TIMESTAMP_BOUND_PATTERN.search(f"ts {operator} {sql_function}(?)")
    concatenated = ast.parse('def probe():\n    return ("ts\\n" " >= ?")\n').body[0]
    assert any(CALL_TIMESTAMP_BOUND_PATTERN.search(value)
               for value in call_timestamp_strings(concatenated, ast.Module(body=[], type_ignores=[])))
    trees = [ast.parse(path.read_text()) for path in CALL_TIMESTAMP_MODULES]
    facts_cache = {}
    scope_cache = {}
    problems, line = inspect_call_timestamp_inventory(trees, CALL_TIMESTAMP_REVIEW, facts_cache, scope_cache)
    print(f"untouched: {'RED' if problems else 'GREEN'}; {line}")
    assert not problems, "\n".join(problems)
    introduced = list(trees)
    introduced[0] = copy.copy(trees[0])
    introduced[0].body = list(trees[0].body)
    introduced[0].body.append(ast.parse('def introduced_call_bound():\n    return "SELECT 1 FROM calls WHERE ts>=?"\n').body[0])
    missing_attachment = list(trees)
    missing_attachment[0] = copy.deepcopy(trees[0])
    reader = call_timestamp_function_scopes(missing_attachment[0], CALL_TIMESTAMP_MODULES[0].stem)["ledger_read.read_recent_calls"]
    attachment = next(node for node in call_timestamp_owned_nodes(reader)
                      if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                      and node.func.id == "_read_call_rows_with_disclosure")
    attachment.func.id = "undisclosed_read_for_mutation"
    missing_day_attachment = list(trees)
    missing_day_attachment[0] = copy.deepcopy(trees[0])
    advisor = call_timestamp_function_scopes(missing_day_attachment[0], CALL_TIMESTAMP_MODULES[0].stem)["ledger_read.read_advisor_evidence"]
    for node in call_timestamp_owned_nodes(advisor):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in {"_read_call_rows_with_disclosure", "_stream_call_rows_with_disclosure"}):
            node.func.id = "undisclosed_day_read_for_mutation"
    dropped = dict(CALL_TIMESTAMP_REVIEW)
    dropped.pop("ledger_read.read_advisor_evidence")
    stale = dict(CALL_TIMESTAMP_REVIEW)
    stale["ledger_read.nonexistent_guard_mutation"] = ("NAMED_GAP", "Deliberately nonexistent mutation.")
    mutations = []
    outside_index = len(CALL_TIMESTAMP_BINDING_MODULES)
    for label, statement, index in (
        ("between", 'return "SELECT 1 FROM calls WHERE c.ts BETWEEN ? AND ?"', 0),
        ("named parameter", 'return "SELECT 1 FROM calls WHERE calls.ts >= :cutoff"', 0),
        ("reversed operands", 'return "SELECT 1 FROM calls WHERE ? <= ts"', 0),
        ("interpolated bound", 'return f"SELECT 1 FROM calls WHERE ts >= {cutoff}"', 0),
        ("interpolated column", 'return f"SELECT 1 FROM calls WHERE {column} >= ?"', 0),
        ("outside binding modules", 'return "SELECT 1 FROM calls WHERE ts >= ?"', outside_index),
        ("coalesce wrapped", 'return "SELECT 1 FROM calls WHERE coalesce(ts, 0) >= ?"', 0),
        ("datetime wrapped", 'return "SELECT 1 FROM calls WHERE datetime(ts) >= ?"', 0),
        ("substring wrapped", 'return "SELECT 1 FROM calls WHERE substr(ts, 1, 19) < ?"', 0),
        ("cast wrapped", 'return "SELECT 1 FROM calls WHERE CAST(ts AS TEXT) <= ?"', 0),
        ("parenthesised", 'return "SELECT 1 FROM calls WHERE (ts) > ?"', 0),
        ("concatenation wrapped", 'return "SELECT 1 FROM calls WHERE ts || \'\' >= ?"', 0),
        ("in", 'return "SELECT 1 FROM calls WHERE ts IN (?)"', 0),
        ("like", 'return "SELECT 1 FROM calls WHERE ts LIKE ?"', 0),
        ("unknown table", 'return "WHERE coalesce(ts, 0) >= ?"', 0),
        ("split SQL fragment", 'return "SELECT 1 FROM calls", "coalesce(ts, 0) >= ?"', 0),
    ):
        mutated = list(trees)
        mutated[index] = copy.copy(trees[index])
        mutated[index].body = list(trees[index].body)
        mutated[index].body.append(ast.parse(f"def introduced_inventory_mutation():\n    {statement}\n").body[0])
        mutations.append((label, mutated, CALL_TIMESTAMP_REVIEW))
    for label, sources, review in (
        ("introduced bound", introduced, CALL_TIMESTAMP_REVIEW),
        ("removed disclosure", missing_attachment, CALL_TIMESTAMP_REVIEW),
        ("removed day disclosure", missing_day_attachment, CALL_TIMESTAMP_REVIEW),
        ("dropped entry", trees, dropped),
        ("stale entry", trees, stale),
        *mutations,
    ):
        mutation_problems, mutation_line = inspect_call_timestamp_inventory(sources, review, facts_cache, scope_cache)
        print(f"mutation {label}: {'RED' if mutation_problems else 'GREEN'}; {mutation_line}")
        assert mutation_problems, f"mutation escaped: {label}"


def test_applied_null_bounds_are_disclosed(tmp_path):
    from test_call_day_start_boundary import seed_boundary_partition_ledger
    from spendguard.store.spend_search import ledger_read
    from spendguard.store.spend_search.call_time_disclosure import get_call_time_disclosure

    path = tmp_path / "null-bound.sqlite"
    seed_boundary_partition_ledger(path)
    invocations = (
        ("since and until", lambda: ledger_read.read_calibration_actuals(intent="boundary", path=path)),
        ("since_day", lambda: ledger_read.read_intent_day_token_costs("boundary%", path=path)),
        ("since", lambda: ledger_read.read_intent_routing_calls("boundary%", path=path)),
        ("since", lambda: ledger_read.read_intent_day_model_billed_split("boundary%", path=path)),
        ("since", lambda: ledger_read.read_receipt_lane_activity(None, path=path)),
        ("since", lambda: ledger_read.read_receipt_truncation_groups(None, path=path)),
        ("since", lambda: ledger_read.read_call_intent_cost("boundary", None, path=path)),
        ("since", lambda: ledger_read.read_call_metered_intents(None, path=path)),
        ("since", lambda: ledger_read.count_recent_call_tests("boundary", None, ("realtime",), path=path)),
        ("since", lambda: ledger_read.read_lane_subscription_calls(None, {"api"}, path=path)),
        ("adopted_ts", lambda: ledger_read.read_realized_call_rates("boundary", None, path=path)),
    )
    for parameter, invoke in invocations:
        try:
            invoke()
        except ledger_read.LedgerTimeBoundRequired as error:
            assert parameter in str(error)
        else:
            raise AssertionError((parameter, "required bound accepted"))
    assert get_call_time_disclosure(ledger_read.read_calibration_actuals(chain="missing", path=path)).no_bounds


if __name__ == "__main__":
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as directory:
        test_applied_null_bounds_are_disclosed(Path(directory))
    with tempfile.TemporaryDirectory() as directory:
        test_recent_lane_windows_use_instant_cutoff(Path(directory))
    test_call_timestamp_routing_inventory()
