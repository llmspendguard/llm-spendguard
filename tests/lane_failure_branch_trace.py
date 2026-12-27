"""Measure decision-module branch arcs reached by each lane-failure fixture cell."""
import ast
import functools
import sys
from pathlib import Path

from coverage.parser import PythonParser
from spendguard.analyze.measurement import lane_servability
from spendguard.analyze.treasury import lane_quota_cost
from spendguard.generate.execution import adapters, lane_health
from spendguard.manage.token_operations import lane_recovery

from lane_failure_reference_text import LANE_REFERENCE_FILE, read_lane_failure_reference
from test_lane_failure_decision_grid import observe_lane_failure_cell


LANE_DECISION_MODULES = (adapters, lane_health, lane_recovery, lane_servability, lane_quota_cost)
LANE_COMPREHENSION_SCOPES = ("<listcomp>", "<setcomp>", "<dictcomp>")
LANE_TRACE_REPO = Path(__file__).resolve().parent.parent
LANE_TRACE_SUITE = Path(__file__).parent / "fixtures" / LANE_REFERENCE_FILE


@functools.cache
def lane_statement_first_lines(path):
    """Map each executed source line to coverage's statement start line."""
    source_lines = Path(path).read_text(encoding="utf-8").splitlines()
    parser = PythonParser(filename=path)
    parser.parse_source()
    return {line: parser.first_line(line) for line in range(1, len(source_lines) + 1)}


@functools.cache
def lane_decision_branch_catalog():
    """Return every statically possible branch arc, keyed by its absolute source path."""
    catalog = {}
    for module in LANE_DECISION_MODULES:
        path = str(Path(module.__file__).resolve())
        parser = PythonParser(filename=path)
        parser.parse_source()
        branches = {line for line, count in parser.exit_counts().items() if count > 1}
        catalog[path] = frozenset((start, end) for start, end in parser.arcs() if start in branches)
    return catalog


def catalog_lane_suite_function_arcs():
    """Catalog static arcs by innermost source function for the frozen suite."""
    matches = {}
    for filename, arcs in lane_decision_branch_catalog().items():
        relative = str(Path(filename).relative_to(LANE_TRACE_REPO))
        tree = ast.parse(Path(filename).read_text(encoding="utf-8"), filename=filename)
        functions = [node for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for node in functions:
            nested = [child for child in ast.walk(node) if child is not node
                      and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))]
            owned = {(relative, start, end) for start, end in arcs
                     if node.lineno <= start <= node.end_lineno
                     and not any(child.lineno <= start <= child.end_lineno for child in nested)}
            matches.setdefault(node.name, []).append([list(arc) for arc in sorted(owned)])
    return matches


def report_lane_suite_function_arcs(function_names):
    """Return frozen taken and untaken branch arcs for each named function.

    Unknown or ambiguous names are errors, so a step-2 review cannot silently
    omit a function. The frozen catalog survives later source line shifts.
    """
    recorded = read_lane_failure_reference(LANE_TRACE_SUITE)
    taken = {tuple(arc) for row in recorded["rows"] for arc in row["branches"]}
    matches = recorded["function_arcs"]
    result = {}
    for name in function_names:
        candidates = matches.get(name, [])
        if len(candidates) != 1:
            raise ValueError(f"Expected one source function named {name!r}; found {len(candidates)}")
        owned = {tuple(arc) for arc in candidates[0]}
        result[name] = {"taken": sorted(owned & taken), "untaken": sorted(owned - taken)}
    return result


def observe_lane_failure_traced(cell):
    """Record the whole observable outcome and executed static branch arcs for one cell."""
    catalog = lane_decision_branch_catalog()
    active = {}
    reached = set()
    executed_functions = set()
    relative_paths = {path: str(Path(path).relative_to(LANE_TRACE_REPO)) for path in catalog}
    previous = sys.gettrace()

    def trace_lane_decision(frame, event, arg):
        filename = frame.f_code.co_filename
        if filename not in catalog:
            return None
        if event == "call":
            active[frame] = None
        elif event == "line":
            if active.get(frame) is None and frame.f_code.co_name not in LANE_COMPREHENSION_SCOPES:
                executed_functions.add((relative_paths[filename], frame.f_code.co_firstlineno,
                                        frame.f_code.co_qualname))
            before = active.get(frame)
            line = lane_statement_first_lines(filename)[frame.f_lineno]
            arc = (before, line)
            if arc in catalog[filename]:
                reached.add((str(Path(filename).relative_to(LANE_TRACE_REPO)), *arc))
            active[frame] = line
        elif event == "return":
            before = active.pop(frame, None)
            line = lane_statement_first_lines(filename)[frame.f_lineno]
            loop_exit = (before, line)
            if before != line and loop_exit in catalog[filename]:
                reached.add((str(Path(filename).relative_to(LANE_TRACE_REPO)), *loop_exit))
                before = line
            arc = (before, -frame.f_code.co_firstlineno)
            if arc in catalog[filename]:
                reached.add((str(Path(filename).relative_to(LANE_TRACE_REPO)), *arc))
        return trace_lane_decision

    try:
        sys.settrace(trace_lane_decision)
        observed = observe_lane_failure_cell(**{"guarded_entry": True, **cell})
    finally:
        sys.settrace(previous)
    return {"observed": observed, "branches": [list(arc) for arc in sorted(reached)],
            "executed_functions": [list(item) for item in sorted(executed_functions)]}
