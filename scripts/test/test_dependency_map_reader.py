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
