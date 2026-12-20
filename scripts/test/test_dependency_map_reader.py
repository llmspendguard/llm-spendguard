"""Read recorded test dependencies without imposing a test-selection policy."""

DEPENDENCY_INSTALL_CONFIGURATION = frozenset({'pyproject.toml', 'setup.py'})
# These two untracked files are produced by editable installation; direct_url
# describes installer provenance rather than pyproject content. Both package
# configuration and CI/install changes must therefore select the whole suite.
DEPENDENCY_GENERATED_INSTALL_METADATA = frozenset({
    'src/llm_spendguard.egg-info/entry_points.txt',
    'src/llm_spendguard.egg-info/direct_url.json',
})


def dependency_install_source_paths(paths, tracked_paths=()):
    """Replace reviewed untracked install metadata with its configuration."""
    paths = set(paths)
    generated = DEPENDENCY_GENERATED_INSTALL_METADATA.intersection(paths).difference(tracked_paths)
    if generated:
        paths.difference_update(generated)
        paths.update(DEPENDENCY_INSTALL_CONFIGURATION)
    return paths


def dependency_is_reviewed_test_artifact(path, tracked_paths=()):
    """Recognize repository-local runtime artifact locations, not source files."""
    from pathlib import PurePosixPath

    parts = PurePosixPath(path).parts
    if not parts or path in tracked_paths:
        return False
    # tempfile's generated directory names have a fixed-format random suffix.
    import tempfile
    suffix = parts[1].removeprefix(tempfile.gettempprefix()) if len(parts) > 1 else ''
    random_names = tempfile._RandomNameSequence
    temporary_test_directory = (len(parts) > 1 and parts[0] == 'tests'
                                and parts[1].startswith(tempfile.gettempprefix())
                                and len(suffix) == len(next(random_names()))
                                and all(char in random_names.characters for char in suffix))
    return ('__pycache__' in parts or parts[0] == '.hypothesis'
            or parts[0] == 'gate-duration-records'
            or parts[0].startswith('pytest-cache-files-')
            or temporary_test_directory)


def dependency_tracked_source_paths():
    """Protect every tracked source, including names resembling temporary files."""
    from pathlib import Path
    import subprocess

    root = Path(__file__).resolve().parents[2]
    output = subprocess.check_output(['git', 'ls-files', '-z'], cwd=root)
    return frozenset(output.decode().split('\0'))


def dependency_evidence_for_test(dependency_map, test_file):
    """Return recorded paths and completeness; absent evidence is incomplete."""
    record = dependency_map["tests"].get(test_file)
    if record is None:
        return set(), False
    return set(record["paths"]), record["complete"]


def intersecting_dependency_evidence(dependency_map, changed_paths):
    """Return tests, incomplete tests, and UNOBSERVED paths.

    UNOBSERVED means no recorded evidence; not evidence of no dependency.
    """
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
    return intersecting, incomplete, _unobserved_dependency_paths(dependency_map, changed - covered, incomplete)


def _unobserved_dependency_paths(dependency_map, paths, incomplete):
    """Describe which unobserved paths may have escaped the recorder."""
    non_python = any(record.get('non_python_launches', 0) for record in dependency_map['tests'].values())
    return {path: {'incomplete_tests': set(incomplete), 'non_python_launches': bool(non_python)}
            for path in paths}


MODULE_EXECUTION_UNIT = '<module>'


def _scoped_execution_line_units(source_text, include_declarations=False):
    """Map physical lines to their innermost executable function body."""
    import ast

    tree = ast.parse(source_text)
    result = {}

    def visit(node, scopes):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = (*scopes, node.name)
            start = node.body[0].lineno
            enclosing = '.'.join(scopes) if scopes else MODULE_EXECUTION_UNIT
            declaration_start = min([node.lineno] + [decorator.lineno for decorator in node.decorator_list])
            for line in range(start, node.end_lineno + 1):
                result[line] = {'.'.join(scope)}
            for line in range(declaration_start, max(start, node.lineno + 1)):
                result[line] = {enclosing}
                if include_declarations:
                    result[line].add('.'.join(scope))
            for child in node.body:
                visit(child, scope)
        else:
            for child in ast.iter_child_nodes(node):
                visit(child, scopes)

    visit(tree, ())
    return result


def execution_units_for_lines(source_text, line_numbers, *, scope_cache=None):
    """Reduce recorded lines to scoped function and module-level units."""
    if scope_cache is None:
        units_by_line = _scoped_execution_line_units(source_text)
    else:
        if source_text not in scope_cache:
            scope_cache[source_text] = _scoped_execution_line_units(source_text)
        units_by_line = scope_cache[source_text]
    return set().union(*(units_by_line.get(line, {MODULE_EXECUTION_UNIT})
                         for line in line_numbers))


def all_execution_units_for_source(source_text, *, scope_cache=None):
    """Return every executable scope for a conservatively recorded file."""
    if scope_cache is None:
        units_by_line = _scoped_execution_line_units(source_text, include_declarations=True)
    else:
        if source_text not in scope_cache:
            scope_cache[source_text] = _scoped_execution_line_units(source_text, include_declarations=True)
        units_by_line = scope_cache[source_text]
    return {MODULE_EXECUTION_UNIT} | {unit for units in units_by_line.values() for unit in units}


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
    """Return tests, incomplete tests, UNOBSERVED paths and unparseable paths.

    Trees map repository-relative paths to whole source text. Non-Python files use
    their existing load evidence. This reports evidence, never selection policy.
    UNOBSERVED means no recorded evidence; not evidence of no dependency.
    """
    changed_units = set()
    unparseable = []
    for path in changed_paths:
        if path.endswith('.py'):
            try:
                changed_units.update((path, unit) for unit in _changed_line_units(
                    old_tree.get(path, ''), new_tree.get(path, '')))
            except (SyntaxError, ValueError, TypeError):
                unparseable.append(path)
                known = {MODULE_EXECUTION_UNIT}
                try:
                    lookup = _scoped_execution_line_units(old_tree.get(path, ''), include_declarations=True)
                    known.update(unit for units in lookup.values() for unit in units)
                except (SyntaxError, ValueError, TypeError):
                    pass
                for record in dependency_map['tests'].values():
                    known.update(record.get('units', {}).get(path, []))
                changed_units.update((path, unit) for unit in known)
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
    missing = changed_units - covered
    unobserved = _unobserved_dependency_paths(dependency_map, {path for path, _ in missing}, incomplete)
    for path, unit in missing:
        unobserved[path].setdefault('units', set()).add(unit)
    return intersecting, incomplete, unobserved, sorted(unparseable)
