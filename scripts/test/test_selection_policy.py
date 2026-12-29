"""Fail-safe selection from complete dependency evidence for a merge base."""

import ast
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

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
    'scripts/test/chunked_suite.py', 'scripts/test/test_selection_plan.py',
    'scripts/test/test_selection_policy.py', 'scripts/test/test_dependency_recording.py',
    'scripts/test/test_dependency_map_reader.py', 'scripts/test/dependency_execution_coverage.ini',
    'scripts/test/dependency_process_journal.py', 'scripts/test/dependency_child_observation.py',
    'scripts/test/dependency_isolated_child_bootstrap.py',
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

# New catalog review artifacts have no path in a merge-base dependency map.
# Their review contract is checked by this test even when the files are added together.
SELECTION_DECLARED_PATH_TESTS = {
    'scripts/catalog/': ('tests/test_catalog_batch_state_contract.py',),
}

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


def tests_listing_changed_directories(dependency_map, changed_paths):
    """Return the tests that listed, or may have listed, the directory of a change.

    An added file may sit in a new directory nobody could list; it then belongs to
    its nearest listed ancestor, where the new directory itself appeared.
    """
    listers = {}
    # Without listing evidence nobody can say which directories the test scans.
    selected = {test_file for test_file, record in dependency_map['tests'].items()
                if 'listed_directories' not in record}
    for test_file, record in dependency_map['tests'].items():
        for directory in record.get('listed_directories', ()):
            listers.setdefault(directory, set()).add(test_file)
    for path, status in changed_paths.items():
        parents = [str(parent) for parent in PurePosixPath(path).parents]
        candidates = parents if status == 'A' else parents[:1]
        selected |= next((listers[directory] for directory in candidates if directory in listers), set())
    return selected


def tests_reading_siblings_named_elsewhere(dependency_map, changed_paths):
    """Return tests that may have taken an added file's siblings from an unseen listing.

    A program such as git can hand a test the file names; the recorder then sees the
    launch and the reads but no listing. Reading means opened without being executed.
    """
    kinds = {(PurePosixPath(path).parent, PurePosixPath(path).suffix)
             for path, status in changed_paths.items() if status == 'A'}
    return {test_file for test_file, record in dependency_map['tests'].items()
            if record.get('non_python_launches')
            and any((PurePosixPath(path).parent, PurePosixPath(path).suffix) in kinds
                    for path in record.get('opened_paths', ())
                    if path != test_file and path not in record.get('units', {}))}


def valid_dependency_record(record):
    """Report whether one test's record has the shape selection relies on."""
    return (isinstance(record, dict) and isinstance(record.get('complete'), bool)
            and all(isinstance(paths, list) and all(isinstance(path, str) for path in paths)
                    for paths in (record.get('paths'), record.get('listed_directories', []))))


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
                          read_branch_point=None, read_current=None):
    """Return test paths and a reason; trust only a clean inventory map for ``recorded_commit``.

    ``changed_paths`` maps repository-relative paths to git status letters since
    the branch point. The caller obtains both inventories independently. The two
    readers return a file's text at the branch point and now, or None; without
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
        return full('dependency map inventory differs from recorded commit inventory')
    if set(base_suite) - suite:
        return full('a mapped test is absent from the current inventory')
    unrecorded_tests = suite - set(base_suite)
    if not set(CORE_TEST_REASONS) <= suite:
        return full('core test missing from current inventory')
    if not all(valid_dependency_record(record) for record in records.values()):
        return full('invalid dependency record')
    if records and not any('listed_directories' in record for record in records.values()):
        return full('dependency map was recorded before directory listings were')
    changed_tests = set(changed_paths) & suite
    # A changed test is also data: another test may read it, so it is looked up too.
    evidence_paths = dict(changed_paths)
    version_readers = set()
    if (changed_paths.get(SELECTION_VERSION_DECLARATION) == 'M' and read_branch_point and read_current
            and only_version_value_changed(read_branch_point(SELECTION_VERSION_DECLARATION),
                                           read_current(SELECTION_VERSION_DECLARATION))):
        del evidence_paths[SELECTION_VERSION_DECLARATION]
        version_readers = tests_naming_package_version(dependency_map, read_current)
    selected, incomplete, unobserved = intersecting_dependency_evidence(dependency_map, evidence_paths)
    selected |= version_readers | tests_listing_changed_directories(dependency_map, evidence_paths)
    selected |= tests_reading_siblings_named_elsewhere(dependency_map, evidence_paths)
    unmapped = set()
    for path in set(unobserved) - changed_tests:
        declared = {test for prefix, tests in SELECTION_DECLARED_PATH_TESTS.items()
                    if path.startswith(prefix) for test in tests}
        if declared:
            selected |= declared
            continue
        if changed_paths[path] != 'A':
            unmapped.add(path)
        elif not (path.startswith(SELECTION_SOURCE_PREFIX) or path.endswith(SELECTION_SOURCE_SUFFIXES)):
            readers = tests_reading_record_siblings(dependency_map, path)
            selected |= readers
            if not readers:
                unmapped.add(path)
    if unmapped:
        return full('unmapped paths: ' + ', '.join(sorted(unmapped)))
    result = (set(CORE_TEST_REASONS) | selected | incomplete | changed_tests | unrecorded_tests) & suite
    return {'tests': sorted(result), 'reason': 'core, mapped, incomplete, changed and unrecorded tests',
            'full': False, 'gap': False}
