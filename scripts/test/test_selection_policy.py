"""Fail-safe selection from complete dependency evidence for a merge base."""

import ast
from fnmatch import fnmatchcase

if __package__:
    from .test_dependency_map_reader import intersecting_dependency_evidence
else:
    from test_dependency_map_reader import intersecting_dependency_evidence

# Repo-wide contracts must be checked even when no runtime dependency is observed.
CORE_TEST_REASONS = {
    'tests/test_architectural_fitness_guards.py': 'architectural boundaries and complexity ratchets',
    'tests/test_structure_counts_only_go_down.py': 'repository-wide import structure counts',
    'tests/test_names_stay_unique.py': 'repository-wide name uniqueness',
    'tests/test_gate_timing_currency.py': 'test timing ratchet currency',
    'tests/test_capability_surface_output_pins.py': 'capability surface output pins',
    'tests/test_capability_registry_baseline.py': 'capability registry baseline',
    'tests/test_domain_exports_resolve.py': 'domain export resolution',
    'tests/test_defined_case_reachability_guard.py': 'script test case reachability',
    'tests/test_mcp_registration_door.py': 'MCP registration and contracts',
}

# Explicit path contracts; these patterns describe file locations, not meaning.
SELECTION_ALWAYS_FULL_PATTERNS = (
    'tests/conftest.py', 'tests/test_runner.py', 'tests/_gate_shard_plan.py',
    'tests/_real_registry_guard.py', 'tests/_runner_budget_calibration.py',
    'scripts/test/chunked_suite.py', 'scripts/test/prepush_ci_parity_gate.py',
    'scripts/test/shadow_test_selection.py', 'scripts/test/test_selection_plan.py',
    'scripts/test/test_selection_policy.py', 'scripts/test/test_dependency_recording.py',
    'scripts/test/test_dependency_map_reader.py', 'scripts/test/dependency_execution_coverage.ini',
)

SELECTION_SOURCE_PREFIX = 'src/'
SELECTION_SOURCE_SUFFIXES = ('.py',)
SELECTION_TEST_PREFIX = 'tests/'

# Committed records that repository checks read as a whole directory. A file added
# here has no record of its own, but its readers are the tests that read its siblings.
SELECTION_RECORD_DIRECTORIES = (
    'architecture/architectural_complexity_reviews/',
    'architecture/architectural_complexity_records/',
    'architecture/domain_context_assignments/',
    'docs/',
    'tests/fixtures/',
)

# Every test imports this file, so execution cannot tell which tests use its value.
SELECTION_VERSION_DECLARATION = 'src/spendguard/platform/_version.py'
SELECTION_VERSION_SYMBOL = '__version__'
SELECTION_VERSION_REFERENCES = (SELECTION_VERSION_SYMBOL, '_version.py', 'platform._version', 'import _version')


def tests_reading_record_siblings(dependency_map, path):
    """Return the tests that read files beside an added record, or an empty set."""
    directory = next((prefix for prefix in SELECTION_RECORD_DIRECTORIES if path.startswith(prefix)), None)
    if directory is None:
        return set()
    return {test_file for test_file, record in dependency_map['tests'].items()
            if any(recorded.startswith(directory) or recorded == directory.rstrip('/')
                   for recorded in record['paths'])}


def only_version_value_changed(old_source, new_source):
    """Report whether two version files differ in nothing but the version string."""
    shapes = []
    for source in (old_source, new_source):
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, TypeError):
            return False
        declared = [node.value for node in tree.body
                    if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                    and [getattr(target, 'id', None) for target in node.targets] == [SELECTION_VERSION_SYMBOL]]
        if len(declared) != 1:
            return False
        declared[0].value = ''
        shapes.append(ast.dump(tree))
    return shapes[0] == shapes[1]


def tests_naming_package_version(dependency_map, read_current):
    """Return tests that read the version file, or whose own files name the version."""
    names_version = {}

    def file_names_version(path):
        if path not in names_version:
            text = read_current(path)
            names_version[path] = text is None or any(name in text for name in SELECTION_VERSION_REFERENCES)
        return names_version[path]

    return {test_file for test_file, record in dependency_map['tests'].items()
            if SELECTION_VERSION_DECLARATION in record.get('opened_paths', record['paths'])
            or any(file_names_version(path) for path in {test_file, *record['paths']}
                   if path.startswith(SELECTION_TEST_PREFIX) and path.endswith(SELECTION_SOURCE_SUFFIXES))}


def choose_test_selection(dependency_map, suite, changed_paths, recorded_commit, *, base_suite=None, force_full=False,
                          read_recorded=None, read_current=None):
    """Return test paths and a reason; trust only a clean inventory map for ``recorded_commit``.

    ``changed_paths`` maps repository-relative paths to git status letters since
    ``recorded_commit``. The caller obtains both inventories independently. The two
    readers return a file's text at the recorded commit and now, or None; without
    them a version bump selects every test that loads the version file. ``gap``
    marks a full run caused by missing evidence rather than by the change itself.
    """
    suite = set(suite)

    def full(reason, gap=True):
        return {'tests': sorted(suite), 'reason': reason, 'full': True, 'gap': gap}

    if force_full:
        return full('full suite explicitly requested', gap=False)
    for path, status in sorted(changed_paths.items()):
        if any(fnmatchcase(path, pattern) for pattern in SELECTION_ALWAYS_FULL_PATTERNS):
            return full(f'always-full path: {path}', gap=False)
        if status not in ('A', 'M'):
            return full(f'unsupported or deleted path: {path} ({status})', gap=False)
    if not isinstance(dependency_map, dict) or not recorded_commit:
        return full('dependency map or merge base missing')
    if dependency_map.get('commit') != recorded_commit or dependency_map.get('dirty') is not False:
        return full('dependency map is stale or was recorded from a dirty tree')
    records = dependency_map.get('tests')
    if base_suite is None or not isinstance(records, dict) or set(records) != set(base_suite):
        return full('dependency map inventory differs from merge-base inventory')
    if (suite - set(base_suite)) - set(changed_paths) or set(base_suite) - suite:
        return full('current inventory changes are not accounted for by changed tests')
    if not set(CORE_TEST_REASONS) <= suite:
        return full('core test missing from current inventory')
    for record in records.values():
        if (not isinstance(record, dict) or not isinstance(record.get('paths'), list)
                or not all(isinstance(path, str) for path in record['paths'])
                or not isinstance(record.get('complete'), bool)):
            return full('invalid dependency record')
    changed_tests = set(changed_paths) & suite
    other_paths = set(changed_paths) - changed_tests
    version_readers = set()
    if (changed_paths.get(SELECTION_VERSION_DECLARATION) == 'M' and read_recorded and read_current
            and only_version_value_changed(read_recorded(SELECTION_VERSION_DECLARATION),
                                           read_current(SELECTION_VERSION_DECLARATION))):
        other_paths.remove(SELECTION_VERSION_DECLARATION)
        version_readers = tests_naming_package_version(dependency_map, read_current)
    selected, incomplete, unobserved = intersecting_dependency_evidence(dependency_map, other_paths)
    selected |= version_readers
    unmapped = set()
    for path in unobserved:
        if changed_paths[path] != 'A':
            unmapped.add(path)
        elif not (path.startswith(SELECTION_SOURCE_PREFIX) or path.endswith(SELECTION_SOURCE_SUFFIXES)):
            readers = tests_reading_record_siblings(dependency_map, path)
            selected |= readers
            if not readers:
                unmapped.add(path)
    if unmapped:
        return full('unmapped paths: ' + ', '.join(sorted(unmapped)))
    result = (set(CORE_TEST_REASONS) | selected | incomplete | changed_tests) & suite
    return {'tests': sorted(result), 'reason': 'core, mapped, incomplete and changed tests', 'full': False, 'gap': False}
