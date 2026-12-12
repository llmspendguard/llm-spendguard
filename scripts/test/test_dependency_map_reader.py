"""Read recorded test dependencies without imposing a test-selection policy."""


def dependency_evidence_for_test(dependency_map, test_file):
    """Return recorded paths and completeness; absent evidence is incomplete."""
    record = dependency_map["tests"].get(test_file)
    if record is None:
        return set(), False
    return set(record["paths"]), record["complete"]


def intersecting_dependency_evidence(dependency_map, changed_paths):
    """Return intersecting tests, incomplete tests, and paths without evidence."""
    changed = set(changed_paths)
    intersecting = set()
    incomplete = set()
    covered = set()
    for test_file in dependency_map["tests"]:
        paths, complete = dependency_evidence_for_test(dependency_map, test_file)
        if paths & changed:
            intersecting.add(test_file)
        if not complete:
            incomplete.add(test_file)
        covered.update(paths)
    return intersecting, incomplete, changed - covered


MODULE_EXECUTION_UNIT = '<module>'


def _scoped_execution_line_units(source_text, include_declarations=False):
    """Map physical lines to their innermost executable function body."""
    import ast

    tree = ast.parse(source_text)
    result = {}

    def visit(node, scopes):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = (*scopes, node.name)
            start = node.body[0].lineno
            for line in range(node.lineno, start):
                result[line] = {MODULE_EXECUTION_UNIT}
                if include_declarations:
                    result[line].add('.'.join(scope))
            for line in range(start, node.end_lineno + 1):
                result[line] = {'.'.join(scope)}
            if start == node.lineno:
                result[start].add(MODULE_EXECUTION_UNIT)
            for decorator in node.decorator_list:
                for line in range(decorator.lineno, decorator.end_lineno + 1):
                    result[line] = {MODULE_EXECUTION_UNIT}
            for child in node.body:
                visit(child, scope)
        elif isinstance(node, ast.ClassDef):
            scope = (*scopes, node.name)
            for line in range(node.lineno, node.end_lineno + 1):
                result[line] = {MODULE_EXECUTION_UNIT}
            for child in node.body:
                visit(child, scope)
        else:
            for child in ast.iter_child_nodes(node):
                visit(child, scopes)

    visit(tree, ())
    return result


def execution_units_for_lines(source_text, line_numbers):
    """Reduce recorded lines to scoped function and module-level units."""
    units_by_line = _scoped_execution_line_units(source_text)
    return set().union(*(units_by_line.get(line, {MODULE_EXECUTION_UNIT})
                         for line in line_numbers))


def _changed_line_units(old_source, new_source):
    from difflib import SequenceMatcher

    old_lines = old_source.splitlines(keepends=True)
    new_lines = new_source.splitlines(keepends=True)
    old_numbers = set()
    new_numbers = set()
    for tag, old_start, old_end, new_start, new_end in SequenceMatcher(
        a=old_lines, b=new_lines, autojunk=False
    ).get_opcodes():
        if tag != 'equal':
            old_numbers.update(range(old_start + 1, old_end + 1))
            new_numbers.update(range(new_start + 1, new_end + 1))
    result = set()
    for source, numbers in ((old_source, old_numbers), (new_source, new_numbers)):
        lookup = _scoped_execution_line_units(source, include_declarations=True)
        for line in numbers:
            result.update(lookup.get(line, {MODULE_EXECUTION_UNIT}))
    return result


def function_change_evidence(dependency_map, old_tree, new_tree, changed_paths):
    """Return intersecting tests, incomplete tests and changed units without evidence.

    Trees map repository-relative paths to whole source text. Non-Python files use
    their existing load evidence. This reports evidence, never selection policy.
    """
    changed_units = set()
    for path in changed_paths:
        if path.endswith('.py'):
            changed_units.update((path, unit) for unit in _changed_line_units(
                old_tree.get(path, ''), new_tree.get(path, '')))
        else:
            changed_units.add((path, MODULE_EXECUTION_UNIT))
    intersecting, incomplete, covered = set(), set(), set()
    for test_file, record in dependency_map['tests'].items():
        if not record.get('complete', False) or 'units' not in record:
            incomplete.add(test_file)
        units = {(path, unit) for path, names in record.get('units', {}).items()
                 for unit in names}
        units.update((path, MODULE_EXECUTION_UNIT) for path in record.get('paths', []))
        if units & changed_units:
            intersecting.add(test_file)
        covered.update(units)
    return intersecting, incomplete, changed_units - covered
