"""Structure counts may only go down: each gate fails on one new violation and names it.

``run_architectural_fitness_gate`` holds three counts to a recorded baseline: imports written with a
module name that only the legacy shim table keeps alive, imports whose importing module sits in a lower
declared layer than the module it imports, and the number of package source files. Every proof builds a
small package in a scratch directory, so the whole measured tree is known. The last proof runs the three
gates on this repository through the readiness manifest.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-structure-counts-only-go-down-")

import json
import os
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

from spendguard.analyze.assurance import architectural_fitness as fitness
from spendguard.analyze.assurance import capability_readiness as readiness

STRUCTURE_REPOSITORY = Path(__file__).resolve().parents[1]
STRUCTURE_REPOSITORY_SCAN_ROOTS = ("src/spendguard", "tests", "scripts")
STRUCTURE_FIXTURE_SETTINGS = {"package": "spendguard", "source_root": "src/spendguard"}
STRUCTURE_SOURCE_SCOPE = STRUCTURE_FIXTURE_SETTINGS["source_root"]
STRUCTURE_EXTRA_SCOPE = "checks"
STRUCTURE_ABSENT_SCOPE = "absent_checks"
STRUCTURE_BASELINE_KEY = "recorded_structure_counts"
STRUCTURE_COUNTED = "counted"
STRUCTURE_UNEVALUATED = "unevaluated"
STRUCTURE_LEGACY_IMPORTS = "legacy_name_imports"
STRUCTURE_WRONG_WAY_IMPORTS = "wrong_way_layer_imports"
STRUCTURE_SOURCE_FILES = "package_source_files"
STRUCTURE_READINESS_ITEMS = {
    "architecture-legacy-name-imports": STRUCTURE_LEGACY_IMPORTS,
    "architecture-wrong-way-layer-imports": STRUCTURE_WRONG_WAY_IMPORTS,
    "architecture-package-source-files": STRUCTURE_SOURCE_FILES,
}
STRUCTURE_LOWERING_NOTICE = "can be lowered for:"
STRUCTURE_NOTHING_TO_LOWER = STRUCTURE_LOWERING_NOTICE + " none"
STRUCTURE_REVIEW_KEY = "reviewed_fixture_unevaluated_import"
STRUCTURE_REVIEW_JUSTIFICATION = "Scratch import that cannot be evaluated, reviewed for the structure-count proof."

STRUCTURE_LEGACY_MODULE = "spendguard.fixture_moved"
STRUCTURE_CURRENT_MODULE = "spendguard.store.fixture_moved"
STRUCTURE_FIXTURE_SHIM = {"legacy_module": STRUCTURE_LEGACY_MODULE, "current_module": STRUCTURE_CURRENT_MODULE,
                          "moved_in_phase": "fixture"}
STRUCTURE_STORE_CONTEXT = "fixture_store_context"
STRUCTURE_INSIDE_FILE = "src/spendguard/fixture_caller.py"
STRUCTURE_NESTED_FILE = "src/spendguard/store/fixture_peer.py"
STRUCTURE_OUTSIDE_FILE = "checks/check_fixture.py"
STRUCTURE_ADDED_FILE = "src/spendguard/store/fixture_added.py"
STRUCTURE_BROKEN_SOURCE = "def broken_fixture(:\n"
STRUCTURE_INSIDE_CURRENT_IMPORT = "from .store import fixture_moved\n"
STRUCTURE_INSIDE_LEGACY_IMPORT = "from . import fixture_moved\n"
STRUCTURE_NESTED_CURRENT_IMPORT = "from . import fixture_moved\n"
STRUCTURE_NESTED_LEGACY_IMPORT = "from .. import fixture_moved\n"
STRUCTURE_OUTSIDE_CURRENT_IMPORT = "from spendguard.store import fixture_moved\n"
STRUCTURE_OUTSIDE_LEGACY_IMPORT = "from spendguard import fixture_moved\n"
STRUCTURE_COMPUTED_IMPORT = "import importlib\n\n\ndef load_fixture(name):\n    return importlib.import_module(name)\n"
STRUCTURE_COMPUTED_IMPORT_LINE = "line 5"
STRUCTURE_ALIAS_LEGACY_IMPORT = "from importlib import import_module as load\nload('spendguard.fixture_moved')\n"
STRUCTURE_ALIAS_MODULE_IMPORT = "import importlib as il\nil.import_module('spendguard.fixture_moved')\n"
STRUCTURE_LOCAL_LOOKALIKE_IMPORT = "def import_module(name):\n    return name\nimport_module('spendguard.fixture_moved')\n"
STRUCTURE_ALIAS_COMPUTED_IMPORT = "from importlib import import_module as load\nload(name)\n"
STRUCTURE_OTHER_COMPUTED_IMPORT = "import importlib\n\n\ndef load_fixture(other):\n    return importlib.import_module(other)\n"
STRUCTURE_OTHER_COMPUTED_FILE = "checks/other_computed.py"
STRUCTURE_VANISHING_FILE = "checks/vanishing_fixture.py"
STRUCTURE_ABSOLUTE_HIGH_IMPORT = "import spendguard.high.high_worker\n"
STRUCTURE_DYNAMIC_HIGH_IMPORT = "import importlib\nimportlib.import_module('spendguard.high.high_worker')\n"
STRUCTURE_ALIAS_HIGH_IMPORT = "from importlib import import_module as load\nload('spendguard.high.high_worker')\n"
STRUCTURE_MODULE_ALIAS_HIGH_IMPORT = "import importlib as il\nil.import_module('spendguard.high.high_worker')\n"
STRUCTURE_ABSOLUTE_DYNAMIC_WITH_PACKAGE = "import importlib\nimportlib.import_module('fixture_moved', package='spendguard')\n"
STRUCTURE_LEGACY_FIXTURE_SOURCES = {
    "src/spendguard/__init__.py": "",
    "src/spendguard/store/__init__.py": "",
    "src/spendguard/store/fixture_moved.py": "FIXTURE_VALUE = 1\n",
    STRUCTURE_NESTED_FILE: STRUCTURE_NESTED_CURRENT_IMPORT,
    STRUCTURE_INSIDE_FILE: STRUCTURE_INSIDE_CURRENT_IMPORT,
    STRUCTURE_OUTSIDE_FILE: STRUCTURE_OUTSIDE_CURRENT_IMPORT,
}
# Every way an import can be written with the legacy name, with the number of imported names it adds.
STRUCTURE_OUTSIDE_IMPORT_FORMS = (
    ("import spendguard.fixture_moved\n", 1),
    ("import json, spendguard.fixture_moved as moved\n", 1),
    ("from spendguard import fixture_moved\n", 1),
    ("from spendguard import store, fixture_moved as moved\n", 1),
    ("from spendguard.fixture_moved import FIXTURE_VALUE\n", 1),
    ("from spendguard.fixture_moved import FIXTURE_VALUE, FIXTURE_VALUE as second\n", 2),
    ("import importlib\nimportlib.import_module('spendguard.fixture_moved')\n", 1),
    ("__import__('spendguard.fixture_moved')\n", 1),
    ("def deferred_fixture():\n    from spendguard import fixture_moved\n    return fixture_moved\n", 1),
    ("try:\n    import spendguard.fixture_moved\nexcept ImportError:\n    pass\n", 1),
    ("import spendguard.fixture_moved\nfrom spendguard import fixture_moved\n", 2),
    (STRUCTURE_OUTSIDE_CURRENT_IMPORT, 0),
    ("import spendguard.store.fixture_moved\n", 0),
    ("import json\n", 0),
)
STRUCTURE_INSIDE_IMPORT_FORMS = (
    (STRUCTURE_INSIDE_FILE, STRUCTURE_INSIDE_LEGACY_IMPORT, 1),
    (STRUCTURE_INSIDE_FILE, "from .fixture_moved import FIXTURE_VALUE\n", 1),
    (STRUCTURE_INSIDE_FILE, "import importlib\nimportlib.import_module('.fixture_moved', __package__)\n", 1),
    (STRUCTURE_INSIDE_FILE, STRUCTURE_INSIDE_CURRENT_IMPORT, 0),
    (STRUCTURE_NESTED_FILE, STRUCTURE_NESTED_LEGACY_IMPORT, 1),
    (STRUCTURE_NESTED_FILE, "from ..fixture_moved import FIXTURE_VALUE\n", 1),
    (STRUCTURE_NESTED_FILE, STRUCTURE_NESTED_CURRENT_IMPORT, 0),
)

STRUCTURE_LOW_FILE = "src/spendguard/low/low_worker.py"
STRUCTURE_HIGH_FILE = "src/spendguard/high/high_worker.py"
STRUCTURE_SPAN_FILE = "src/spendguard/span/span_worker.py"
STRUCTURE_UNTAGGED_FILE = "src/spendguard/untagged/untagged_worker.py"
STRUCTURE_LOW_MODULE = "spendguard.low.low_worker"
STRUCTURE_HIGH_MODULE = "spendguard.high.high_worker"
STRUCTURE_SPAN_MODULE = "spendguard.span.span_worker"
STRUCTURE_UNTAGGED_MODULE = "spendguard.untagged.untagged_worker"
STRUCTURE_HIGH_LEGACY_MODULE = "spendguard.fixture_high_legacy"
STRUCTURE_LOW_LAYER = "L0"
STRUCTURE_HIGH_LAYER = "L2"
STRUCTURE_SPAN_LAYER = "L1-L2"
STRUCTURE_MALFORMED_LAYER = "lowest"
STRUCTURE_LOW_CLEAN = "LOW_VALUE = 1\n"
STRUCTURE_HIGH_CLEAN = "from ..low import low_worker\n"
STRUCTURE_SPAN_CLEAN = "SPAN_VALUE = 1\n"
STRUCTURE_LAYER_FIXTURE_SOURCES = {
    "src/spendguard/__init__.py": "",
    "src/spendguard/low/__init__.py": "",
    STRUCTURE_LOW_FILE: STRUCTURE_LOW_CLEAN,
    "src/spendguard/high/__init__.py": "",
    STRUCTURE_HIGH_FILE: STRUCTURE_HIGH_CLEAN,
    "src/spendguard/span/__init__.py": "",
    STRUCTURE_SPAN_FILE: STRUCTURE_SPAN_CLEAN,
    "src/spendguard/untagged/__init__.py": "",
    STRUCTURE_UNTAGGED_FILE: "UNTAGGED_VALUE = 1\n",
}
STRUCTURE_LAYER_FIXTURE_CONTEXTS = (
    {"id": "fixture_low", "surface_module": "spendguard.low", "layer": STRUCTURE_LOW_LAYER},
    {"id": "fixture_high", "surface_module": "spendguard.high", "layer": STRUCTURE_HIGH_LAYER},
    {"id": "fixture_span", "surface_module": "spendguard.span", "layer": STRUCTURE_SPAN_LAYER},
    {"id": "fixture_untagged", "surface_module": "spendguard.untagged"},
)
STRUCTURE_LAYER_FIXTURE_ASSIGNMENTS = {
    "src/spendguard/__init__.py": "fixture_high",
    STRUCTURE_LOW_FILE: "fixture_low",
    STRUCTURE_HIGH_FILE: "fixture_high",
    STRUCTURE_SPAN_FILE: "fixture_span",
    STRUCTURE_UNTAGGED_FILE: "fixture_untagged",
}
STRUCTURE_LAYER_FIXTURE_SHIM = {"legacy_module": STRUCTURE_HIGH_LEGACY_MODULE, "current_module": STRUCTURE_HIGH_MODULE,
                                "moved_in_phase": "fixture"}


def structure_wrong_way_edge(source, target):
    """Spell the identity the gate gives one module importing another."""
    return f"{source} -> {target}"


def structure_package_sources(sources):
    """Fixture files that lie inside the declared package."""
    return [source for source in sources if source.startswith(STRUCTURE_SOURCE_SCOPE + "/")]


def structure_assigned_sources(sources):
    """Package sources that take a context assignment: every module, and the root initializer only."""
    return [source for source in structure_package_sources(sources)
            if Path(source).name != "__init__.py" or Path(source).parent.as_posix() == STRUCTURE_SOURCE_SCOPE]


def write_structure_fixture_sources(root, sources):
    """Write repository-relative source texts beneath a scratch root."""
    for relative, text in sources.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def write_structure_fixture_registry(root, contexts, assignments, shims=()):
    """Write a context registry and one assignment fact for each assigned source."""
    package = root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
    registry = {"contexts": list(contexts), "domain_legacy_path_shims": list(shims)}
    (package / fitness.ARCHITECTURAL_CONTEXT_REGISTRY_RESOURCE).write_text(json.dumps(registry))
    for source, context_id in assignments.items():
        fact = fitness.architectural_context_assignment_path(package, source)
        fact.parent.mkdir(parents=True, exist_ok=True)
        fact.write_text(json.dumps({"context_id": context_id}))


def structure_fixture_baseline_path(root):
    return root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / fitness.ARCHITECTURAL_BASELINE_RESOURCE


def write_structure_fixture_baseline(root, recorded):
    """Write a scratch baseline; an empty record means no structure count has been recorded yet."""
    structure_fixture_baseline_path(root).write_text(
        json.dumps({**STRUCTURE_FIXTURE_SETTINGS, STRUCTURE_BASELINE_KEY: recorded}))


def read_structure_fixture_record(root, count_name):
    return json.loads(structure_fixture_baseline_path(root).read_text())[STRUCTURE_BASELINE_KEY][count_name]


def structure_scope_record(counted=(), unevaluated=()):
    """One recorded scope: each named identity holds a weight of one."""
    return {STRUCTURE_COUNTED: dict.fromkeys(counted, 1), STRUCTURE_UNEVALUATED: dict.fromkeys(unevaluated, 1)}


def write_structure_legacy_import_fixture(root):
    """A package with one moved module, a caller inside it, and a second scan root outside it."""
    write_structure_fixture_sources(root, STRUCTURE_LEGACY_FIXTURE_SOURCES)
    write_structure_fixture_registry(
        root,
        contexts=[{"id": STRUCTURE_STORE_CONTEXT, "surface_module": "spendguard.store", "layer": STRUCTURE_LOW_LAYER}],
        assignments=dict.fromkeys(structure_assigned_sources(STRUCTURE_LEGACY_FIXTURE_SOURCES), STRUCTURE_STORE_CONTEXT),
        shims=[STRUCTURE_FIXTURE_SHIM],
    )


def write_structure_layer_fixture(root, contexts=STRUCTURE_LAYER_FIXTURE_CONTEXTS):
    """Four contexts: a low and a high layer, one spanning a layer range, and one with no layer."""
    write_structure_fixture_sources(root, STRUCTURE_LAYER_FIXTURE_SOURCES)
    write_structure_fixture_registry(root, contexts, STRUCTURE_LAYER_FIXTURE_ASSIGNMENTS, [STRUCTURE_LAYER_FIXTURE_SHIM])


def run_structure_count_gate(root, count_name):
    return fitness.run_architectural_fitness_gate(context={"repo_root": root}, invariant=count_name)


def structure_outcome_text(outcome):
    """Everything one gate run reported, so a proof can ask what it named."""
    return "\n".join((outcome.status, outcome.detail, *outcome.evidence))


def assert_structure_count_fails_on_one_violation(root, count_name, violate, repair, named, unnamed=()):
    """The clean tree passes, one violation fails and is named, and removing it passes again."""
    clean = run_structure_count_gate(root, count_name)
    assert clean.status == "PASS", structure_outcome_text(clean)
    violate()
    failed = run_structure_count_gate(root, count_name)
    reported = structure_outcome_text(failed)
    assert failed.status == "FAIL", reported
    for fragment in named:
        assert fragment in reported, (fragment, reported)
    for fragment in unnamed:
        assert fragment not in reported, (fragment, reported)
    repair()
    repaired = run_structure_count_gate(root, count_name)
    assert repaired.status == "PASS", structure_outcome_text(repaired)


def assert_structure_count_lowers_then_holds(root, count_name, scope, lower, restore, scan_roots=()):
    """Record a count, lower it, tighten the record with its generator, and prove the tighter record holds."""
    recorded = fitness.regenerate_architectural_structure_count_baseline(root, count_name, scan_roots=scan_roots)
    assert recorded["updated"] is True, recorded
    held = run_structure_count_gate(root, count_name)
    assert held.status == "PASS" and STRUCTURE_NOTHING_TO_LOWER in held.detail, structure_outcome_text(held)
    unchanged = fitness.regenerate_architectural_structure_count_baseline(root, count_name)
    assert unchanged["updated"] is False and not unchanged["refused"], unchanged
    lower()
    lowered = run_structure_count_gate(root, count_name)
    assert lowered.status == "PASS", structure_outcome_text(lowered)
    assert scope in lowered.detail.partition(STRUCTURE_LOWERING_NOTICE)[2], lowered.detail
    tightened = fitness.regenerate_architectural_structure_count_baseline(root, count_name)
    assert tightened["updated"] is True, tightened
    tight = run_structure_count_gate(root, count_name)
    assert tight.status == "PASS" and STRUCTURE_NOTHING_TO_LOWER in tight.detail, structure_outcome_text(tight)
    restore()
    raised = run_structure_count_gate(root, count_name)
    assert raised.status == "FAIL", structure_outcome_text(raised)
    before = structure_fixture_baseline_path(root).read_text()
    refused = fitness.regenerate_architectural_structure_count_baseline(root, count_name)
    assert refused["updated"] is False and refused["refused"], refused
    assert structure_fixture_baseline_path(root).read_text() == before


def structure_refusal_text(action):
    """The error an action raises; completing without one is itself the failure."""
    try:
        action()
    except (ValueError, SyntaxError) as error:
        return str(error)
    raise AssertionError("the action completed although it had to be refused")


def test_legacy_name_import_gate_fails_on_one_new_import_and_names_it():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_legacy_import_fixture(root)
        write_structure_fixture_baseline(root, {STRUCTURE_LEGACY_IMPORTS: {
            STRUCTURE_SOURCE_SCOPE: structure_scope_record(), STRUCTURE_EXTRA_SCOPE: structure_scope_record()}})
        assert_structure_count_fails_on_one_violation(
            root, STRUCTURE_LEGACY_IMPORTS,
            violate=lambda: write_structure_fixture_sources(root, {STRUCTURE_OUTSIDE_FILE: STRUCTURE_OUTSIDE_LEGACY_IMPORT}),
            repair=lambda: write_structure_fixture_sources(root, {STRUCTURE_OUTSIDE_FILE: STRUCTURE_OUTSIDE_CURRENT_IMPORT}),
            named=(STRUCTURE_OUTSIDE_FILE, STRUCTURE_LEGACY_MODULE, STRUCTURE_CURRENT_MODULE, "line 1", "exceeds"),
            unnamed=(STRUCTURE_INSIDE_FILE, STRUCTURE_NESTED_FILE),
        )
        assert_structure_count_fails_on_one_violation(
            root, STRUCTURE_LEGACY_IMPORTS,
            violate=lambda: write_structure_fixture_sources(root, {STRUCTURE_INSIDE_FILE: STRUCTURE_INSIDE_LEGACY_IMPORT}),
            repair=lambda: write_structure_fixture_sources(root, {STRUCTURE_INSIDE_FILE: STRUCTURE_INSIDE_CURRENT_IMPORT}),
            named=(STRUCTURE_INSIDE_FILE, STRUCTURE_LEGACY_MODULE, "exceeds"),
            unnamed=(STRUCTURE_OUTSIDE_FILE, STRUCTURE_NESTED_FILE),
        )


def test_wrong_way_layer_import_gate_fails_on_one_new_import_and_names_it():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_layer_fixture(root)
        write_structure_fixture_baseline(root, {STRUCTURE_WRONG_WAY_IMPORTS: {STRUCTURE_SOURCE_SCOPE: structure_scope_record()}})
        wrong_way = structure_wrong_way_edge(STRUCTURE_LOW_MODULE, STRUCTURE_HIGH_MODULE)
        right_way = structure_wrong_way_edge(STRUCTURE_HIGH_MODULE, STRUCTURE_LOW_MODULE)
        for written in ("from ..high import high_worker\n", "from .. import fixture_high_legacy\n"):
            assert_structure_count_fails_on_one_violation(
                root, STRUCTURE_WRONG_WAY_IMPORTS,
                violate=lambda written=written: write_structure_fixture_sources(root, {STRUCTURE_LOW_FILE: written}),
                repair=lambda: write_structure_fixture_sources(root, {STRUCTURE_LOW_FILE: STRUCTURE_LOW_CLEAN}),
                named=(wrong_way, STRUCTURE_LOW_FILE + ":1", STRUCTURE_LOW_LAYER, STRUCTURE_HIGH_LAYER, "exceeds"),
                unnamed=(right_way, STRUCTURE_HIGH_FILE),
            )


def test_package_source_file_gate_fails_on_one_new_file_and_names_it():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_fixture_sources(root, STRUCTURE_LEGACY_FIXTURE_SOURCES)
        recorded_files = structure_package_sources(STRUCTURE_LEGACY_FIXTURE_SOURCES)
        write_structure_fixture_baseline(root, {STRUCTURE_SOURCE_FILES: {
            STRUCTURE_SOURCE_SCOPE: structure_scope_record(counted=recorded_files)}})
        assert_structure_count_fails_on_one_violation(
            root, STRUCTURE_SOURCE_FILES,
            violate=lambda: write_structure_fixture_sources(root, {STRUCTURE_ADDED_FILE: "ADDED_VALUE = 1\n"}),
            repair=(root / STRUCTURE_ADDED_FILE).unlink,
            named=(STRUCTURE_ADDED_FILE, f"{len(recorded_files) + 1} counted exceeds {len(recorded_files)} recorded"),
            unnamed=(STRUCTURE_INSIDE_FILE, STRUCTURE_NESTED_FILE),
        )
        # One file replaced by another leaves the count where it was: the count did not go up.
        (root / STRUCTURE_INSIDE_FILE).unlink()
        write_structure_fixture_sources(root, {STRUCTURE_ADDED_FILE: "ADDED_VALUE = 1\n"})
        swapped = run_structure_count_gate(root, STRUCTURE_SOURCE_FILES)
        assert swapped.status == "PASS", structure_outcome_text(swapped)


def test_every_written_form_of_a_legacy_name_is_counted():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_legacy_import_fixture(root)
        write_structure_fixture_baseline(root, {})
        settings = fitness.load_architectural_fitness_baseline(root)
        scopes = (STRUCTURE_SOURCE_SCOPE, STRUCTURE_EXTRA_SCOPE)
        forms = [(STRUCTURE_OUTSIDE_FILE, written, expected) for written, expected in STRUCTURE_OUTSIDE_IMPORT_FORMS]
        for changed_file, written, expected in (*forms, *STRUCTURE_INSIDE_IMPORT_FORMS):
            write_structure_fixture_sources(root, {**STRUCTURE_LEGACY_FIXTURE_SOURCES, changed_file: written})
            measured = fitness.measure_architectural_legacy_name_imports(root, settings, scopes)
            counted = {name: weight for scope in scopes for name, weight in measured[scope][STRUCTURE_COUNTED].items()}
            assert counted == ({changed_file: expected} if expected else {}), (changed_file, written, counted)
            assert not any(measured[scope][STRUCTURE_UNEVALUATED] for scope in scopes), (written, measured)


def test_dynamic_import_binding_recognizes_aliases_and_excludes_local_lookalike():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_legacy_import_fixture(root)
        write_structure_fixture_baseline(root, {})
        settings = fitness.load_architectural_fitness_baseline(root)
        scopes = (STRUCTURE_SOURCE_SCOPE, STRUCTURE_EXTRA_SCOPE)
        for written, counted_weight, unevaluated_weight in (
            (STRUCTURE_ALIAS_LEGACY_IMPORT, 1, 0),
            (STRUCTURE_ALIAS_MODULE_IMPORT, 1, 0),
            (STRUCTURE_ALIAS_COMPUTED_IMPORT, 0, 1),
            (STRUCTURE_LOCAL_LOOKALIKE_IMPORT, 0, 0),
        ):
            write_structure_fixture_sources(root, {STRUCTURE_OUTSIDE_FILE: written})
            measured = fitness.measure_architectural_legacy_name_imports(root, settings, scopes)
            outside = measured[STRUCTURE_EXTRA_SCOPE]
            assert outside[STRUCTURE_COUNTED].get(STRUCTURE_OUTSIDE_FILE, 0) == counted_weight, written
            assert sum(outside[STRUCTURE_UNEVALUATED].values()) == unevaluated_weight, written


def test_replaced_unevaluated_import_is_unreviewed_even_at_same_total():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_legacy_import_fixture(root)
        write_structure_fixture_sources(root, {STRUCTURE_OUTSIDE_FILE: STRUCTURE_COMPUTED_IMPORT})
        write_structure_fixture_baseline(root, {})
        fitness.regenerate_architectural_structure_count_baseline(
            root, STRUCTURE_LEGACY_IMPORTS, scan_roots=(STRUCTURE_EXTRA_SCOPE,))
        write_structure_fixture_sources(root, {STRUCTURE_OUTSIDE_FILE: "\n" + STRUCTURE_COMPUTED_IMPORT})
        shifted = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        assert shifted.status == "PASS", structure_outcome_text(shifted)
        write_structure_fixture_sources(root, {STRUCTURE_OUTSIDE_FILE: STRUCTURE_OTHER_COMPUTED_IMPORT})
        changed_expression = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        assert changed_expression.status == "UNREVIEWED", structure_outcome_text(changed_expression)
        write_structure_fixture_sources(root, {
            STRUCTURE_OUTSIDE_FILE: STRUCTURE_OUTSIDE_CURRENT_IMPORT,
            STRUCTURE_OTHER_COMPUTED_FILE: STRUCTURE_COMPUTED_IMPORT,
        })
        outcome = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        reported = structure_outcome_text(outcome)
        assert outcome.status == "UNREVIEWED", reported
        assert STRUCTURE_OTHER_COMPUTED_FILE in reported, reported


def test_wrong_way_gate_covers_absolute_static_and_literal_dynamic_imports():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_layer_fixture(root)
        write_structure_fixture_baseline(root, {STRUCTURE_WRONG_WAY_IMPORTS: {
            STRUCTURE_SOURCE_SCOPE: structure_scope_record()}})
        for written in (STRUCTURE_ABSOLUTE_HIGH_IMPORT, STRUCTURE_DYNAMIC_HIGH_IMPORT,
                        STRUCTURE_ALIAS_HIGH_IMPORT, STRUCTURE_MODULE_ALIAS_HIGH_IMPORT):
            assert_structure_count_fails_on_one_violation(
                root, STRUCTURE_WRONG_WAY_IMPORTS,
                violate=lambda written=written: write_structure_fixture_sources(root, {STRUCTURE_LOW_FILE: written}),
                repair=lambda: write_structure_fixture_sources(root, {STRUCTURE_LOW_FILE: STRUCTURE_LOW_CLEAN}),
                named=(structure_wrong_way_edge(STRUCTURE_LOW_MODULE, STRUCTURE_HIGH_MODULE), STRUCTURE_LOW_FILE),
            )


def test_absolute_dynamic_target_ignores_package_argument():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_legacy_import_fixture(root)
        write_structure_fixture_sources(root, {STRUCTURE_OUTSIDE_FILE: STRUCTURE_ABSOLUTE_DYNAMIC_WITH_PACKAGE})
        write_structure_fixture_baseline(root, {})
        settings = fitness.load_architectural_fitness_baseline(root)
        measured = fitness.measure_architectural_legacy_name_imports(
            root, settings, (STRUCTURE_SOURCE_SCOPE, STRUCTURE_EXTRA_SCOPE))
        outside = measured[STRUCTURE_EXTRA_SCOPE]
        assert not outside[STRUCTURE_COUNTED], outside
        assert not outside[STRUCTURE_UNEVALUATED], outside


def test_lower_legacy_name_import_count_passes_and_lowers_the_record():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_legacy_import_fixture(root)
        write_structure_fixture_sources(root, {STRUCTURE_INSIDE_FILE: STRUCTURE_INSIDE_LEGACY_IMPORT,
                                               STRUCTURE_OUTSIDE_FILE: STRUCTURE_OUTSIDE_LEGACY_IMPORT})
        write_structure_fixture_baseline(root, {})
        assert_structure_count_lowers_then_holds(
            root, STRUCTURE_LEGACY_IMPORTS, STRUCTURE_EXTRA_SCOPE,
            lower=lambda: write_structure_fixture_sources(root, {STRUCTURE_OUTSIDE_FILE: STRUCTURE_OUTSIDE_CURRENT_IMPORT}),
            restore=lambda: write_structure_fixture_sources(root, {STRUCTURE_OUTSIDE_FILE: STRUCTURE_OUTSIDE_LEGACY_IMPORT}),
            scan_roots=(STRUCTURE_EXTRA_SCOPE,),
        )
        assert read_structure_fixture_record(root, STRUCTURE_LEGACY_IMPORTS) == {
            STRUCTURE_SOURCE_SCOPE: structure_scope_record(counted=[STRUCTURE_INSIDE_FILE]),
            STRUCTURE_EXTRA_SCOPE: structure_scope_record(),
        }
        # The same import moved to another file of the same scan root is not a rise.
        write_structure_fixture_sources(root, {STRUCTURE_OUTSIDE_FILE: STRUCTURE_OUTSIDE_CURRENT_IMPORT,
                                               STRUCTURE_INSIDE_FILE: STRUCTURE_INSIDE_CURRENT_IMPORT,
                                               STRUCTURE_NESTED_FILE: STRUCTURE_NESTED_LEGACY_IMPORT})
        moved = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        assert moved.status == "PASS", structure_outcome_text(moved)


def test_lower_wrong_way_layer_import_count_passes_and_lowers_the_record():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_layer_fixture(root)
        write_structure_fixture_sources(root, {STRUCTURE_LOW_FILE: "from ..high import high_worker\nfrom .. import span\n"})
        write_structure_fixture_baseline(root, {})
        assert_structure_count_lowers_then_holds(
            root, STRUCTURE_WRONG_WAY_IMPORTS, STRUCTURE_SOURCE_SCOPE,
            lower=lambda: write_structure_fixture_sources(root, {STRUCTURE_LOW_FILE: "from ..high import high_worker\n"}),
            restore=lambda: write_structure_fixture_sources(
                root, {STRUCTURE_LOW_FILE: "from ..high import high_worker\nfrom ..span import span_worker\n"}),
        )
        assert read_structure_fixture_record(root, STRUCTURE_WRONG_WAY_IMPORTS) == {STRUCTURE_SOURCE_SCOPE: structure_scope_record(
            counted=[structure_wrong_way_edge(STRUCTURE_LOW_MODULE, STRUCTURE_HIGH_MODULE)])}


def test_lower_package_source_file_count_passes_and_lowers_the_record():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_fixture_sources(root, STRUCTURE_LEGACY_FIXTURE_SOURCES)
        write_structure_fixture_baseline(root, {})
        assert_structure_count_lowers_then_holds(
            root, STRUCTURE_SOURCE_FILES, STRUCTURE_SOURCE_SCOPE,
            lower=(root / STRUCTURE_NESTED_FILE).unlink,
            restore=lambda: write_structure_fixture_sources(root, {STRUCTURE_ADDED_FILE: "ADDED_VALUE = 1\n"}),
        )
        remaining = [source for source in structure_package_sources(STRUCTURE_LEGACY_FIXTURE_SOURCES)
                     if source != STRUCTURE_NESTED_FILE]
        assert read_structure_fixture_record(root, STRUCTURE_SOURCE_FILES) == {
            STRUCTURE_SOURCE_SCOPE: structure_scope_record(counted=remaining)}


def test_file_that_cannot_be_parsed_fails_every_structure_count():
    broken_inside = "src/spendguard/broken_fixture.py"
    cases = (
        (STRUCTURE_LEGACY_IMPORTS, "checks/broken_fixture.py", STRUCTURE_BROKEN_SOURCE.encode()),
        (STRUCTURE_LEGACY_IMPORTS, "checks/undecodable_fixture.py", b"FIXTURE_VALUE = '\xff\xfe'\n"),
        (STRUCTURE_LEGACY_IMPORTS, broken_inside, STRUCTURE_BROKEN_SOURCE.encode()),
        (STRUCTURE_WRONG_WAY_IMPORTS, broken_inside, STRUCTURE_BROKEN_SOURCE.encode()),
        (STRUCTURE_SOURCE_FILES, broken_inside, STRUCTURE_BROKEN_SOURCE.encode()),
    )
    for count_name, broken_file, broken_bytes in cases:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            write_structure_legacy_import_fixture(root)
            write_structure_fixture_baseline(root, {})
            scan_roots = (STRUCTURE_EXTRA_SCOPE,) if count_name == STRUCTURE_LEGACY_IMPORTS else ()
            fitness.regenerate_architectural_structure_count_baseline(root, count_name, scan_roots=scan_roots)
            assert run_structure_count_gate(root, count_name).status == "PASS"
            (root / broken_file).write_bytes(broken_bytes)
            if broken_file == broken_inside:
                write_structure_fixture_registry(
                    root, [{"id": STRUCTURE_STORE_CONTEXT, "surface_module": "spendguard.store", "layer": STRUCTURE_LOW_LAYER}],
                    {broken_inside: STRUCTURE_STORE_CONTEXT}, [STRUCTURE_FIXTURE_SHIM])
            failed = run_structure_count_gate(root, count_name)
            reported = structure_outcome_text(failed)
            assert failed.status == "FAIL", (count_name, broken_file, reported)
            assert Path(broken_file).name in reported, (count_name, broken_file, reported)
            # A record is never written from a tree that could not be read in full.
            before = structure_fixture_baseline_path(root).read_text()
            refusal = structure_refusal_text(
                lambda root=root, count_name=count_name: fitness.regenerate_architectural_structure_count_baseline(
                    root, count_name))
            assert Path(broken_file).name in refusal, refusal
            assert structure_fixture_baseline_path(root).read_text() == before


def test_import_that_cannot_be_evaluated_is_reported_apart_from_pass_and_fail():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_legacy_import_fixture(root)
        write_structure_fixture_baseline(root, {})
        fitness.regenerate_architectural_structure_count_baseline(
            root, STRUCTURE_LEGACY_IMPORTS, scan_roots=(STRUCTURE_EXTRA_SCOPE,))
        write_structure_fixture_sources(root, {STRUCTURE_OUTSIDE_FILE: STRUCTURE_COMPUTED_IMPORT})
        unreviewed = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        reported = structure_outcome_text(unreviewed)
        assert unreviewed.status == "UNREVIEWED", reported
        for fragment in (STRUCTURE_OUTSIDE_FILE, STRUCTURE_COMPUTED_IMPORT_LINE, "computed at run time",
                         "1 could not be evaluated (0 recorded)"):
            assert fragment in reported, (fragment, reported)
        # A new item of this kind is recorded only with a review, and stays reported after it.
        refusal = structure_refusal_text(
            lambda: fitness.regenerate_architectural_structure_count_baseline(root, STRUCTURE_LEGACY_IMPORTS))
        assert "reviewed justification" in refusal, refusal
        reviewed = fitness.regenerate_architectural_structure_count_baseline(
            root, STRUCTURE_LEGACY_IMPORTS, reviewed_justification=STRUCTURE_REVIEW_JUSTIFICATION,
            reviewed_justification_key=STRUCTURE_REVIEW_KEY)
        assert reviewed["updated"] is True, reviewed
        baseline = json.loads(structure_fixture_baseline_path(root).read_text())
        assert baseline[STRUCTURE_REVIEW_KEY] == STRUCTURE_REVIEW_JUSTIFICATION
        assert baseline[STRUCTURE_BASELINE_KEY][STRUCTURE_LEGACY_IMPORTS][STRUCTURE_EXTRA_SCOPE] == {
            STRUCTURE_COUNTED: {}, STRUCTURE_UNEVALUATED: {
                STRUCTURE_OUTSIDE_FILE + ": importlib.import_module(name)": 1}}
        recorded = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        assert recorded.status == "PASS", structure_outcome_text(recorded)
        assert "1 could not be evaluated (1 recorded)" in recorded.detail, recorded.detail
        # A relative import outside the package is evaluated only when the module it names sits beside the file.
        write_structure_fixture_sources(root, {"checks/check_sibling.py": "SIBLING_VALUE = 1\n",
                                               "checks/check_second.py": "from . import check_sibling\n"})
        beside = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        assert beside.status == "PASS", structure_outcome_text(beside)
        write_structure_fixture_sources(root, {"checks/check_second.py": "from ... import fixture_moved\n"})
        detached = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        reported = structure_outcome_text(detached)
        assert detached.status == "UNREVIEWED", reported
        assert "checks/check_second.py" in reported and "2 could not be evaluated (1 recorded)" in reported, reported
        # A counted rise is a failure even while something else cannot be evaluated.
        write_structure_fixture_sources(root, {STRUCTURE_INSIDE_FILE: STRUCTURE_INSIDE_LEGACY_IMPORT})
        both = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        reported = structure_outcome_text(both)
        assert both.status == "FAIL", reported
        assert STRUCTURE_INSIDE_FILE in reported and "checks/check_second.py" in reported, reported


def test_layer_range_and_missing_layer_are_reported_as_not_evaluated():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_layer_fixture(root)
        write_structure_fixture_baseline(root, {})
        fitness.regenerate_architectural_structure_count_baseline(root, STRUCTURE_WRONG_WAY_IMPORTS)
        cases = (
            (STRUCTURE_SPAN_FILE, "from ..high import high_worker\n", "UNREVIEWED",
             (structure_wrong_way_edge(STRUCTURE_SPAN_MODULE, STRUCTURE_HIGH_MODULE), STRUCTURE_SPAN_LAYER, "layer range")),
            (STRUCTURE_LOW_FILE, "from ..span import span_worker\n", "FAIL",
             (structure_wrong_way_edge(STRUCTURE_LOW_MODULE, STRUCTURE_SPAN_MODULE), STRUCTURE_SPAN_LAYER)),
            (STRUCTURE_LOW_FILE, "from ..untagged import untagged_worker\n", "UNREVIEWED",
             (structure_wrong_way_edge(STRUCTURE_LOW_MODULE, STRUCTURE_UNTAGGED_MODULE), "no declared layer")),
            (STRUCTURE_HIGH_FILE, STRUCTURE_HIGH_CLEAN + STRUCTURE_COMPUTED_IMPORT, "UNREVIEWED",
             (STRUCTURE_HIGH_MODULE, "computed at run time", STRUCTURE_HIGH_FILE + ":6")),
            (STRUCTURE_SPAN_FILE, "from ..low import low_worker\n", "PASS", ()),
            (STRUCTURE_HIGH_FILE, STRUCTURE_HIGH_CLEAN + "from ..span import span_worker\n", "PASS", ()),
        )
        for changed_file, written, expected_status, named in cases:
            write_structure_fixture_sources(root, {**STRUCTURE_LAYER_FIXTURE_SOURCES, changed_file: written})
            outcome = run_structure_count_gate(root, STRUCTURE_WRONG_WAY_IMPORTS)
            reported = structure_outcome_text(outcome)
            assert outcome.status == expected_status, (changed_file, written, reported)
            for fragment in named:
                assert fragment in reported, (fragment, reported)
        # A layer tag that cannot be read is a failure, never a module quietly left without a layer.
        write_structure_fixture_sources(root, STRUCTURE_LAYER_FIXTURE_SOURCES)
        malformed = [{**context, "layer": STRUCTURE_MALFORMED_LAYER} if context["id"] == "fixture_low" else context
                     for context in STRUCTURE_LAYER_FIXTURE_CONTEXTS]
        write_structure_layer_fixture(root, malformed)
        unreadable = run_structure_count_gate(root, STRUCTURE_WRONG_WAY_IMPORTS)
        assert unreadable.status == "FAIL" and STRUCTURE_MALFORMED_LAYER in unreadable.detail, structure_outcome_text(unreadable)


def test_missing_scan_root_or_record_fails_closed():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_legacy_import_fixture(root)
        write_structure_fixture_baseline(root, {})
        for count_name in STRUCTURE_READINESS_ITEMS.values():
            unrecorded = run_structure_count_gate(root, count_name)
            assert unrecorded.status == "FAIL" and "No recorded baseline" in unrecorded.detail, structure_outcome_text(unrecorded)
        write_structure_fixture_baseline(root, {STRUCTURE_LEGACY_IMPORTS: {
            STRUCTURE_SOURCE_SCOPE: structure_scope_record(), STRUCTURE_ABSENT_SCOPE: structure_scope_record()}})
        absent = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        assert absent.status == "FAIL" and STRUCTURE_ABSENT_SCOPE in absent.detail, structure_outcome_text(absent)
        # A record that lost the package's own scope cannot stand in for it.
        write_structure_fixture_baseline(root, {STRUCTURE_LEGACY_IMPORTS: {STRUCTURE_EXTRA_SCOPE: structure_scope_record()}})
        partial = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        assert partial.status == "FAIL" and STRUCTURE_SOURCE_SCOPE in partial.detail, structure_outcome_text(partial)
        # The two package-only counts refuse a second scan root instead of measuring it as if it were the package.
        for count_name in (STRUCTURE_WRONG_WAY_IMPORTS, STRUCTURE_SOURCE_FILES):
            refusal = structure_refusal_text(lambda count_name=count_name: fitness.regenerate_architectural_structure_count_baseline(
                root, count_name, scan_roots=(STRUCTURE_EXTRA_SCOPE,)))
            assert STRUCTURE_SOURCE_SCOPE in refusal, refusal


def test_listed_file_vanishes_but_remaining_scan_stays_available():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_legacy_import_fixture(root)
        write_structure_fixture_baseline(root, {})
        fitness.regenerate_architectural_structure_count_baseline(
            root, STRUCTURE_LEGACY_IMPORTS, scan_roots=(STRUCTURE_EXTRA_SCOPE,))
        victim = root / STRUCTURE_VANISHING_FILE
        victim.write_text("VALUE = 1\n")
        original_read = Path.read_bytes

        def remove_before_read(path):
            if path == victim:
                victim.unlink()
            return original_read(path)

        with patch.object(Path, "read_bytes", remove_before_read):
            outcome = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        assert outcome.status == "PASS", structure_outcome_text(outcome)
        assert STRUCTURE_OUTSIDE_FILE in fitness.collect_architectural_scan_units(root, STRUCTURE_EXTRA_SCOPE)[0]


def test_architectural_listing_omits_only_a_vanished_folder():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        scan_root = root / STRUCTURE_EXTRA_SCOPE
        scan_root.mkdir()
        retained = scan_root / "retained.py"
        retained.write_text("VALUE = 1\n")
        hidden = scan_root / ".hidden"
        hidden.mkdir()
        (hidden / "hidden.py").write_text("VALUE = 2\n")
        linked = scan_root / "linked"
        linked.symlink_to(hidden, target_is_directory=True)
        vanished = scan_root / "vanished"
        vanished.mkdir()
        (vanished / "gone.py").write_text("VALUE = 3\n")
        original_scandir = os.scandir
        removed = []

        def remove_before_open(path):
            if not isinstance(path, int) and Path(path) == vanished:
                shutil.rmtree(vanished)
                removed.append(True)
            return original_scandir(path)

        with patch.object(os, "scandir", remove_before_open):
            parsed, unparseable = fitness.collect_architectural_scan_units(root, STRUCTURE_EXTRA_SCOPE)
        assert removed and not vanished.exists()
        assert set(parsed) == {f"{STRUCTURE_EXTRA_SCOPE}/retained.py",
                               f"{STRUCTURE_EXTRA_SCOPE}/.hidden/hidden.py"}
        assert not unparseable
        assert fitness.list_architectural_source_files(
            scan_root, fitness.ARCHITECTURAL_PYTHON_SOURCE_SUFFIX
        ) == sorted(scan_root.rglob("*.py"))

        unreadable = scan_root / "unreadable"
        unreadable.mkdir()

        def refuse_existing_folder(path):
            if not isinstance(path, int) and Path(path) == unreadable:
                raise PermissionError("fixture remains present")
            return original_scandir(path)

        with patch.object(os, "scandir", refuse_existing_folder):
            try:
                fitness.list_architectural_source_files(scan_root, fitness.ARCHITECTURAL_PYTHON_SOURCE_SUFFIX)
            except PermissionError:
                pass
            else:
                raise AssertionError("existing unreadable folder was omitted")
        try:
            fitness.list_architectural_source_files(
                root / STRUCTURE_ABSENT_SCOPE, fitness.ARCHITECTURAL_PYTHON_SOURCE_SUFFIX
            )
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("missing scan root was omitted")


def test_listed_existing_unreadable_file_keeps_scan_unavailable():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        write_structure_legacy_import_fixture(root)
        write_structure_fixture_baseline(root, {})
        fitness.regenerate_architectural_structure_count_baseline(
            root, STRUCTURE_LEGACY_IMPORTS, scan_roots=(STRUCTURE_EXTRA_SCOPE,))
        victim = root / STRUCTURE_VANISHING_FILE
        victim.write_text("VALUE = 1\n")
        original_read = Path.read_bytes

        def refuse_existing_read(path):
            if path == victim:
                raise PermissionError("fixture remains present")
            return original_read(path)

        with patch.object(Path, "read_bytes", refuse_existing_read):
            unavailable = run_structure_count_gate(root, STRUCTURE_LEGACY_IMPORTS)
        assert unavailable.status == "FAIL" and "unavailable" in unavailable.detail, structure_outcome_text(unavailable)
        assert victim.is_file()


def test_repository_structure_counts_pass_against_their_generated_record():
    _, items = readiness.load_capability_readiness_manifest()
    declared = {item.id: item for item in items}
    recorded = fitness.load_architectural_fitness_baseline(STRUCTURE_REPOSITORY)[STRUCTURE_BASELINE_KEY]
    assert tuple(recorded[STRUCTURE_LEGACY_IMPORTS]) == STRUCTURE_REPOSITORY_SCAN_ROOTS
    for count_name in (STRUCTURE_WRONG_WAY_IMPORTS, STRUCTURE_SOURCE_FILES):
        assert tuple(recorded[count_name]) == STRUCTURE_REPOSITORY_SCAN_ROOTS[:1]
    context = {"repo_root": STRUCTURE_REPOSITORY, "environment_report": None}
    for item_id, count_name in STRUCTURE_READINESS_ITEMS.items():
        item = declared[item_id]
        assert item.section == "architecture" and item.arguments == {"invariant": count_name}, item
        outcome = readiness.evaluate_readiness_manifest_item(item, context)
        assert outcome.status == "PASS", structure_outcome_text(outcome)
        assert all(sum(scope[STRUCTURE_COUNTED].values()) > 0 for scope in recorded[count_name].values()), count_name


if __name__ == "__main__":
    print(f"source under test: {fitness.__file__}")
    test_legacy_name_import_gate_fails_on_one_new_import_and_names_it()
    test_wrong_way_layer_import_gate_fails_on_one_new_import_and_names_it()
    test_package_source_file_gate_fails_on_one_new_file_and_names_it()
    test_every_written_form_of_a_legacy_name_is_counted()
    test_dynamic_import_binding_recognizes_aliases_and_excludes_local_lookalike()
    test_replaced_unevaluated_import_is_unreviewed_even_at_same_total()
    test_wrong_way_gate_covers_absolute_static_and_literal_dynamic_imports()
    test_absolute_dynamic_target_ignores_package_argument()
    test_lower_legacy_name_import_count_passes_and_lowers_the_record()
    test_lower_wrong_way_layer_import_count_passes_and_lowers_the_record()
    test_lower_package_source_file_count_passes_and_lowers_the_record()
    test_file_that_cannot_be_parsed_fails_every_structure_count()
    test_import_that_cannot_be_evaluated_is_reported_apart_from_pass_and_fail()
    test_layer_range_and_missing_layer_are_reported_as_not_evaluated()
    test_missing_scan_root_or_record_fails_closed()
    test_listed_existing_unreadable_file_keeps_scan_unavailable()
    test_listed_file_vanishes_but_remaining_scan_stays_available()
    test_architectural_listing_omits_only_a_vanished_folder()
    test_repository_structure_counts_pass_against_their_generated_record()
    print("structure counts only go down: PASS")
