"""Fail-safe selection from complete dependency evidence for a merge base."""

from fnmatch import fnmatchcase

if __package__:
    from .test_dependency_map_reader import intersecting_dependency_evidence
else:
    from test_dependency_map_reader import intersecting_dependency_evidence

# Repo-wide contracts must be checked even when no runtime dependency is observed.
CORE_TEST_REASONS = {
    'tests/test_architectural_fitness_guards.py': 'architectural boundaries and complexity ratchets',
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
    '.github/*', 'pyproject.toml', '**/pyproject.toml', 'setup.py', 'requirements*.txt',
    '**/requirements*.txt', '*.lock', '**/*.lock', 'Pipfile', 'Pipfile.lock',
    'tests/conftest*', 'tests/test_runner.py', 'tests/_gate_*',
    'scripts/test/chunked_suite.py', 'scripts/test/prepush_ci_parity_gate.py',
    'scripts/test/shadow_test_selection.py', 'scripts/test/test_selection_plan.py',
    'scripts/test/test_selection_policy.py', 'scripts/test/test_dependency_recording.py',
    'scripts/test/test_dependency_map_reader.py', 'scripts/test/dependency_execution_coverage.ini',
    'scripts/test/regenerate_capability_reference.py',
    '*sitecustomize*', '*usercustomize*', '*startup*hook*', '*gate_hook.pth',
    'src/spendguard/platform/setup.py', 'src/spendguard/platform/runner.py',
    'src/spendguard/interface/capability*', 'src/spendguard/capability*',
)
SELECTION_SOURCE_PREFIX = 'src/'
SELECTION_SOURCE_SUFFIXES = ('.py',)


def choose_test_selection(dependency_map, suite, changed_paths, merge_base, *, base_suite=None, force_full=False):
    """Return test paths and a reason; trust only a clean exact-base inventory map.

    ``changed_paths`` maps repository-relative paths to git status letters. The
    caller obtains both inventories and the exact merge base independently.
    """
    suite = set(suite)

    def full(reason):
        return {'tests': sorted(suite), 'reason': reason, 'full': True}

    if force_full:
        return full('full suite explicitly requested')
    for path, status in sorted(changed_paths.items()):
        if any(fnmatchcase(path, pattern) for pattern in SELECTION_ALWAYS_FULL_PATTERNS):
            return full(f'always-full path: {path}')
        if status not in ('A', 'M'):
            return full(f'unsupported or deleted path: {path} ({status})')
    if not isinstance(dependency_map, dict) or not merge_base:
        return full('dependency map or merge base missing')
    if dependency_map.get('commit') != merge_base or dependency_map.get('dirty') is not False:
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
    selected, incomplete, unobserved = intersecting_dependency_evidence(dependency_map, other_paths)
    unobserved = {path: evidence for path, evidence in unobserved.items()
                  if changed_paths[path] != 'A' or not (path.startswith(SELECTION_SOURCE_PREFIX)
                                                         or path.endswith(SELECTION_SOURCE_SUFFIXES))}
    if unobserved:
        return full('unmapped paths: ' + ', '.join(sorted(unobserved)))
    result = (set(CORE_TEST_REASONS) | selected | incomplete | changed_tests) & suite
    return {'tests': sorted(result), 'reason': 'core, mapped, incomplete and changed tests', 'full': False}
