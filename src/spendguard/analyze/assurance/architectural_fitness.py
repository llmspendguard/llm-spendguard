"""Offline architectural fitness functions; measured bars and scope live in data."""

import ast
import contextlib
import fcntl
import importlib.util
import inspect
import io
import json
import math
import os
from pathlib import Path
import stat
import shutil
import subprocess
import sys
import tempfile
import uuid

from ... import config
from .capability_readiness import CapabilityReadinessEvidence

ARCHITECTURAL_BASELINE_RESOURCE = "architectural_fitness_baseline.json"
ARCHITECTURAL_FACT_RELATIVE_ROOT = Path("architecture")
ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY = "architectural_complexity_records"
ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY = "architectural_complexity_reviews"
ARCHITECTURAL_CONTEXT_ASSIGNMENT_DIRECTORY = "domain_context_assignments"
ARCHITECTURAL_FACT_DIRECTORIES = (ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY, ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY,
                                  ARCHITECTURAL_CONTEXT_ASSIGNMENT_DIRECTORY)
ARCHITECTURAL_JSON_SUFFIX = ".json"
ARCHITECTURAL_PYTHON_SOURCE_SUFFIX = ".py"
ARCHITECTURAL_FACT_STAGING_PREFIX = ".architectural-fact-"
ARCHITECTURAL_FACT_STAGING_MODE = 0o600
ARCHITECTURAL_PACKAGE_RELATIVE_ROOT = Path("src") / "spendguard"
ARCHITECTURAL_LAYER_CONFIGURATION_FILENAME = "architecture.ini"
ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX = "reviewed_"
ARCHITECTURAL_LARGEST_SCC_CEILING_KEY = "max_largest_scc_size"
ARCHITECTURAL_CYCLIC_EDGE_CEILING_KEY = "max_cyclic_edge_count"
ARCHITECTURAL_LEGACY_SHIM_COUNT_CEILING_KEY = "max_legacy_shim_count"
ARCHITECTURAL_DYNAMIC_IMPORT_BASELINE_KEY = "recorded_dynamic_spendguard_imports"
ARCHITECTURAL_BOUNDARY_BASELINE_KEY = "recorded_cross_context_nonsurface_imports"
ARCHITECTURAL_LEGACY_FLAT_MODULE_BASELINE_KEY = "recorded_legacy_flat_modules"
ARCHITECTURAL_BOUNDARY_SHIM_KEY = "boundary_exempt_shim_modules"
ARCHITECTURAL_CONTEXT_REGISTRY_RESOURCE = "domain_context_registry.json"
ARCHITECTURAL_LEGACY_SHIM_REGISTRY_KEY = "domain_legacy_path_shims"
ARCHITECTURAL_LEGACY_SHIM_MODULE_KEY = "legacy_module"
ARCHITECTURAL_CURRENT_SHIM_MODULE_KEY = "current_module"
ARCHITECTURAL_CONTEXT_ASSIGNMENT_KEY = "context_id"
ARCHITECTURAL_CONTEXT_LAYER_KEY = "layer"
ARCHITECTURAL_LAYER_TAG_PREFIX = "L"
ARCHITECTURAL_LAYER_RANGE_SEPARATOR = "-"
ARCHITECTURAL_IMPORT_EDGE_SEPARATOR = " -> "
ARCHITECTURAL_COMPUTED_IMPORT_TARGET = "<computed at run time>"
ARCHITECTURAL_IMPORTLIB_MODULE = "importlib"
ARCHITECTURAL_IMPORT_MODULE_FUNCTION = "import_module"
ARCHITECTURAL_BUILTIN_IMPORT_FUNCTION = "__import__"
ARCHITECTURAL_IMPORT_MODULE_BINDING = "importlib module"
ARCHITECTURAL_IMPORT_FUNCTION_BINDING = "importlib function"
ARCHITECTURAL_BUILTIN_IMPORT_BINDING = "builtin import"
ARCHITECTURAL_STRUCTURE_COUNT_BASELINE_KEY = "recorded_structure_counts"
ARCHITECTURAL_STRUCTURE_COUNTED_KEY = "counted"
ARCHITECTURAL_STRUCTURE_UNEVALUATED_KEY = "unevaluated"
ARCHITECTURAL_STRUCTURE_CHANNEL_LABELS = {
    ARCHITECTURAL_STRUCTURE_COUNTED_KEY: "counted",
    ARCHITECTURAL_STRUCTURE_UNEVALUATED_KEY: "could not be evaluated",
}


def read_architectural_listed_file(path, reader):
    """Read a listed file, omitting it only when it has since vanished."""
    try:
        return True, reader(path)
    except OSError:
        try:
            path.stat()
        except FileNotFoundError:
            return False, None
        raise


def list_architectural_source_files(root, suffix):
    """List matching files, omitting a listed directory only after it vanishes."""
    root = Path(root)
    if not stat.S_ISDIR(root.stat().st_mode):
        return []
    matching = []
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                children = list(entries)
        except OSError:
            if directory != root:
                try:
                    directory.stat()
                except FileNotFoundError:
                    continue
            raise
        for child in children:
            path = Path(child.path)
            if child.is_dir(follow_symlinks=False):
                pending.append(path)
            elif child.name.endswith(suffix) and child.is_file():
                matching.append(path)
    return sorted(matching)


def validate_architectural_source_identity(source):
    """Validate the canonical repository-relative Python source identity."""
    if (not source or Path(source).as_posix() != source or Path(source).is_absolute()
            or ".." in Path(source).parts or Path(source).suffix != ARCHITECTURAL_PYTHON_SOURCE_SUFFIX):
        raise ValueError(f"Invalid architectural source path: {source}")


def architectural_complexity_record_path(facts, minor, source):
    """Mirror the repository-relative source path beneath its interpreter minor."""
    if not minor or Path(minor).name != minor:
        raise ValueError(f"Invalid complexity record identity: {minor!r}, {source!r}")
    validate_architectural_source_identity(source)
    return facts / ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY / minor / (source + ARCHITECTURAL_JSON_SUFFIX)


def assemble_architectural_complexity_records(facts, complexity, *, allow_incomplete=False):
    """Merge independently stored records and reviews, rejecting invalid identities."""
    records_dir = facts / ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY
    for path in sorted(records_dir.rglob("*")):
        if path.is_dir():
            continue
        try:
            present, content = read_architectural_listed_file(path, Path.read_text)
            if not present:
                continue
            relative = path.relative_to(records_dir)
            minor, *source_parts = relative.parts
            source_record = Path(*source_parts).as_posix()
            if not source_record.endswith(ARCHITECTURAL_JSON_SUFFIX):
                raise ValueError("invalid record suffix")
            source = source_record.removesuffix(ARCHITECTURAL_JSON_SUFFIX)
            if path != architectural_complexity_record_path(facts, minor, source):
                raise ValueError("noncanonical record path")
            files = complexity["interpreters"][minor].setdefault("files", {})
            if source in files:
                raise ValueError("duplicate record")
            record = json.loads(content)
            if not isinstance(record, dict) or set(record) != {"max_cc", "mi"} or any(
                isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                for value in record.values()
            ):
                raise ValueError("invalid metrics")
            files[source] = record
        except (ValueError, KeyError, TypeError, UnicodeError, OSError) as exc:
            raise ValueError(f"Invalid architectural complexity record {path}: {exc}") from exc
    for minor in complexity.get("measured_python_minors", ()):
        if minor not in complexity["interpreters"]:
            raise ValueError(
                f"No reviewed architectural complexity baseline: No architectural complexity records "
                f"for declared Python {minor} in {records_dir}"
            )
    for minor, recorded in complexity["interpreters"].items():
        files = recorded.setdefault("files", {})
        if not files and minor in complexity.get("measured_python_minors", ()):
            raise ValueError(f"No architectural complexity records for declared Python {minor} in {records_dir}")
        if files:
            recorded["measured_extremes"] = {
                "max_cc": max(row["max_cc"] for row in files.values()),
                "mi": min(row["mi"] for row in files.values()),
            }
    reviews = facts / ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY
    transactions = []
    for path in sorted(reviews.glob("*")):
        try:
            present, content = read_architectural_listed_file(path, Path.read_text)
            if not present:
                continue
            key = path.stem
            if path.name != key + ARCHITECTURAL_JSON_SUFFIX or not key.startswith(ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX):
                raise ValueError("invalid review key")
            value = json.loads(content)
            if isinstance(value, dict):
                transactions.append((path, value))
                value = value["justification"]
            if key in complexity or not isinstance(value, str):
                raise ValueError("duplicate or invalid review")
            complexity[key] = value
        except (ValueError, KeyError, TypeError, OSError) as exc:
            raise ValueError(f"Invalid architectural complexity review {path}: {exc}") from exc
    if not allow_incomplete:
        verify_architectural_review_transactions(complexity, transactions)


def verify_architectural_review_transactions(complexity, transactions, *, ignore_path=None):
    """Require every reviewed update to be present or superseded by another review."""
    for path, transaction in transactions:
        if path == ignore_path:
            continue
        try:
            minor = transaction["minor"]
            records = transaction["records"]
            files = complexity["interpreters"][minor]["files"]
            if not isinstance(records, dict) or not records:
                raise ValueError("empty transaction")
            pending = []
            for source, change in records.items():
                reachable = [change["new"]]
                for candidate in reachable:
                    for _, later in transactions:
                        if later["minor"] == minor and source in later["records"]:
                            successor = later["records"][source]
                            if (candidate in [successor["old"], *successor.get("merge_parents", [])]
                                    and successor["new"] not in reachable):
                                reachable.append(successor["new"])
                if files.get(source) not in reachable:
                    pending.append(source)
            if pending:
                raise ValueError(f"Incomplete architectural complexity update {path}: pending {', '.join(pending)}")
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Invalid architectural complexity review {path}: {exc}") from exc


def load_architectural_fitness_baseline(root, *, allow_incomplete=False):
    """Read the reviewed architectural scope and assemble independent measurements."""
    package = Path(root) / ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
    facts = Path(root) / ARCHITECTURAL_FACT_RELATIVE_ROOT
    for name in ARCHITECTURAL_FACT_DIRECTORIES:
        misplaced = package / name
        if misplaced.exists():
            entry = next((path for path in misplaced.rglob("*") if path.is_file()), misplaced)
            raise ValueError(f"Directory {misplaced} must not exist under the package (found {entry}); facts belong under {facts / name}")
    settings = json.loads((package / ARCHITECTURAL_BASELINE_RESOURCE).read_text())
    if "complexity" in settings:
        assemble_architectural_complexity_records(facts, settings["complexity"], allow_incomplete=allow_incomplete)
    elif (facts / ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY).exists():
        raise ValueError(f"Complexity settings missing for records in {facts / ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY}")
    return settings


def load_architectural_context_registry(root):
    """Read the reviewed module-to-context and access-surface registry."""
    path = Path(root) / ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / ARCHITECTURAL_CONTEXT_REGISTRY_RESOURCE
    registry = json.loads(path.read_text())
    misplaced = Path(root) / ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / ARCHITECTURAL_CONTEXT_ASSIGNMENT_DIRECTORY
    if misplaced.exists():
        raise ValueError(f"Directory {misplaced} must not exist under the package; facts belong under {Path(root) / ARCHITECTURAL_FACT_RELATIVE_ROOT / ARCHITECTURAL_CONTEXT_ASSIGNMENT_DIRECTORY}")
    assemble_architectural_context_assignments(Path(root), registry)
    registry[ARCHITECTURAL_BOUNDARY_SHIM_KEY] = sorted(
        declaration[ARCHITECTURAL_LEGACY_SHIM_MODULE_KEY]
        for declaration in registry.get(ARCHITECTURAL_LEGACY_SHIM_REGISTRY_KEY, ())
    )
    return registry


def architectural_context_assignment_path(package, source):
    """Return the canonical independent assignment path for a source file."""
    validate_architectural_source_identity(source)
    return package.parent.parent / ARCHITECTURAL_FACT_RELATIVE_ROOT / ARCHITECTURAL_CONTEXT_ASSIGNMENT_DIRECTORY / (source + ARCHITECTURAL_JSON_SUFFIX)


def architectural_context_partition_sources(package):
    """Return the Python sources that participate in the context partition."""
    return {path for path in list_architectural_source_files(package, ARCHITECTURAL_PYTHON_SOURCE_SUFFIX)
            if path.parent == package or path.name != "__init__.py"}


def read_architectural_context_assignment(root, package, path, contexts, corpus):
    """Read one canonical assignment, identifying every malformed fact by path."""
    assignment_root = root / ARCHITECTURAL_FACT_RELATIVE_ROOT / ARCHITECTURAL_CONTEXT_ASSIGNMENT_DIRECTORY
    try:
        relative = path.relative_to(assignment_root).as_posix()
        if not relative.endswith(ARCHITECTURAL_JSON_SUFFIX):
            raise ValueError("invalid suffix")
        source = relative.removesuffix(ARCHITECTURAL_JSON_SUFFIX)
        if path != architectural_context_assignment_path(package, source):
            raise ValueError("noncanonical assignment path")
        source_path = root / source
        module = ".".join(source_path.relative_to(package).with_suffix("").parts)
        if not source_path.is_file():
            raise ValueError(f"source module missing: {module} ({source_path})")
        if source_path not in corpus:
            raise ValueError(f"source module outside context partition: {module}")
        present, content = read_architectural_listed_file(path, Path.read_text)
        if not present:
            return None
        fact = json.loads(content)
        if not isinstance(fact, dict) or set(fact) != {ARCHITECTURAL_CONTEXT_ASSIGNMENT_KEY}:
            raise ValueError("invalid assignment object")
        context_id = fact[ARCHITECTURAL_CONTEXT_ASSIGNMENT_KEY]
        if not isinstance(context_id, str) or context_id not in contexts:
            raise ValueError(f"unknown context {context_id!r} for {module}")
        return module, context_id
    except (ValueError, KeyError, TypeError, UnicodeError, OSError) as exc:
        raise ValueError(f"Invalid architectural context assignment {path}: {exc}") from exc


def assemble_architectural_context_assignments(root, registry):
    """Assemble assignments in source-path order, checking the complete source partition."""
    package = root / ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
    assignment_root = root / ARCHITECTURAL_FACT_RELATIVE_ROOT / ARCHITECTURAL_CONTEXT_ASSIGNMENT_DIRECTORY
    contexts = {context["id"]: context for context in registry["contexts"]}
    assigned = {}
    corpus = architectural_context_partition_sources(package)
    for context in registry["contexts"]:
        inline = context.get("backing_modules", [])
        if inline:
            module = inline[0]
            source = (ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / (module.replace(".", "/") + ARCHITECTURAL_PYTHON_SOURCE_SUFFIX)).as_posix()
            raise ValueError(f"Inline context assignment {module} belongs in {architectural_context_assignment_path(package, source)}")
        if "backing_modules" in context:
            raise ValueError(f"Inline backing_modules belongs in {assignment_root}")
        context["backing_modules"] = []
    for path in sorted(assignment_root.rglob("*")):
        if path.is_dir():
            continue
        assignment = read_architectural_context_assignment(root, package, path, contexts, corpus)
        if assignment is None:
            continue
        module, context_id = assignment
        if module in assigned:
            raise ValueError(f"Duplicate context assignment {module}: {path}")
        assigned[module] = context_id
        contexts[context_id]["backing_modules"].append(module)
    gaps = {entry["module"] for entry in registry.get("unassigned_modules", ())}
    for source_path in sorted(corpus):
        module = ".".join(source_path.relative_to(package).with_suffix("").parts)
        if module not in assigned and module not in gaps:
            source = source_path.relative_to(root).as_posix()
            example = json.dumps({ARCHITECTURAL_CONTEXT_ASSIGNMENT_KEY: sorted(contexts)[0]}) if contexts else json.dumps({ARCHITECTURAL_CONTEXT_ASSIGNMENT_KEY: ""})
            raise ValueError(f"Missing context assignment for {source_path}; create {architectural_context_assignment_path(package, source)} containing {example}; declared context ids: {sorted(contexts)}")
    for context in registry["contexts"]:
        context["backing_modules"].sort()


def architectural_legacy_shim_table(registry):
    """Map every declared legacy module name to the current module it resolves to."""
    return {
        declaration[ARCHITECTURAL_LEGACY_SHIM_MODULE_KEY]:
            declaration[ARCHITECTURAL_CURRENT_SHIM_MODULE_KEY]
        for declaration in registry.get(ARCHITECTURAL_LEGACY_SHIM_REGISTRY_KEY, ())
    }


def map_architectural_modules_to_contexts(registry):
    """Map each surface and home-context module to its context, and each context to its surface."""
    package = registry["contexts"][0]["surface_module"].split(".", 1)[0]
    home_contexts = {
        module: declaration["home_context"]
        for module, declaration in registry.get("split_modules", {}).items()
    }
    module_context = {}
    context_surfaces = {}
    for context in registry["contexts"]:
        context_id = context["id"]
        surface = context["surface_module"]
        context_surfaces[context_id] = surface
        module_context[surface] = context_id
        for module in context["backing_modules"]:
            if home_contexts.get(module, context_id) == context_id:
                qualified = package if module == "__init__" else package + "." + module
                module_context[qualified] = context_id
    return module_context, context_surfaces


def measure_architectural_boundary_violations(edges, registry):
    """Return cross-context non-surface edges and edges lacking complete context coverage."""
    edges = collapse_architectural_shim_edges(edges, architectural_legacy_shim_table(registry))
    module_context, context_surfaces = map_architectural_modules_to_contexts(registry)
    exempt_sources = set(registry.get(ARCHITECTURAL_BOUNDARY_SHIM_KEY, ()))
    violations = set()
    unassigned = set()
    for source, targets in edges.items():
        for target in targets:
            source_context = module_context.get(source)
            target_context = module_context.get(target)
            if source_context is None or target_context is None:
                unassigned.add((source, target))
            elif (
                source not in exempt_sources
                and source_context != target_context
                and target != context_surfaces[target_context]
            ):
                violations.add((source, target))
    return sorted(violations), sorted(unassigned)


def measure_architectural_toplevel_flat_modules(root, settings):
    """Return direct-child package modules, excluding the package initializer."""
    package_root = Path(root) / settings["source_root"]
    return sorted(
        path.name for path in list_architectural_source_files(
            package_root, ARCHITECTURAL_PYTHON_SOURCE_SUFFIX
        ) if path.parent == package_root and path.name != "__init__.py"
    )


def require_architectural_reviewed_justification(settings, justification, key, *, action, subject):
    """Require a non-empty review under a ``reviewed_`` key that records no different review."""
    if not isinstance(justification, str) or not justification.strip():
        raise ValueError(f"A non-empty reviewed justification is required to {action}")
    if (not isinstance(key, str) or not key.startswith(ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX)
            or key == ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX):
        raise ValueError(f"The {subject} justification key must start with '{ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX}'")
    recorded_justification = settings.get(key)
    if recorded_justification is not None and recorded_justification != justification:
        raise ValueError(f"The justification key already records a different review: {key}")


def regenerate_architectural_boundary_baseline(root, reviewed_justification=None, reviewed_justification_key=None):
    """Record measured boundaries, requiring review when new edges increase debt."""
    root = Path(root).resolve()
    settings = load_architectural_fitness_baseline(root)
    registry = load_architectural_context_registry(root)
    units = collect_architectural_source_units(root, settings)
    measured, unassigned = measure_architectural_boundary_violations(
        collect_architectural_import_edges(units, legacy_modules=architectural_legacy_shim_table(registry)), registry,
    )
    recorded = {tuple(edge) for edge in settings.get(ARCHITECTURAL_BOUNDARY_BASELINE_KEY, ())}
    additions = set(measured) - recorded
    if recorded and not additions and not set(measured) < recorded:
        return {"updated": False, "violations": measured, "unassigned": unassigned}
    if additions:
        require_architectural_reviewed_justification(
            settings, reviewed_justification, reviewed_justification_key,
            action="record new boundary edges", subject="boundary",
        )
    baseline_path = root / ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / ARCHITECTURAL_BASELINE_RESOURCE

    def tighten_architectural_boundary_baseline(data):
        data[ARCHITECTURAL_BOUNDARY_BASELINE_KEY] = [list(edge) for edge in measured]
        if additions:
            data[reviewed_justification_key] = reviewed_justification

    config.update_json(
        baseline_path,
        tighten_architectural_boundary_baseline,
        reason="architectural context boundary ratchet regeneration",
        keep_backups=0,
        required=True,
    )
    return {"updated": True, "violations": measured, "unassigned": unassigned}


def regenerate_architectural_legacy_flat_module_baseline(root):
    """Explicitly record top-level flat modules only when legacy debt shrinks."""
    root = Path(root).resolve()
    settings = load_architectural_fitness_baseline(root)
    measured = measure_architectural_toplevel_flat_modules(root, settings)
    recorded = set(settings.get(ARCHITECTURAL_LEGACY_FLAT_MODULE_BASELINE_KEY, ()))
    if recorded and not set(measured) < recorded:
        return {"updated": False, "modules": measured}
    baseline_path = root / ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / ARCHITECTURAL_BASELINE_RESOURCE

    def tighten_architectural_legacy_flat_module_baseline(data):
        data[ARCHITECTURAL_LEGACY_FLAT_MODULE_BASELINE_KEY] = measured

    config.update_json(
        baseline_path,
        tighten_architectural_legacy_flat_module_baseline,
        reason="architectural top-level flat-module ratchet regeneration",
        keep_backups=0,
        required=True,
    )
    return {"updated": True, "modules": measured}


def collect_architectural_source_units(root, settings):
    """Parse every package source file, including nested packages, without importing it."""
    package_root = Path(root) / settings["source_root"]
    units = {}
    for path in list_architectural_source_files(package_root, ARCHITECTURAL_PYTHON_SOURCE_SUFFIX):
        present, content = read_architectural_listed_file(path, Path.read_text)
        if not present:
            continue
        relative = path.relative_to(package_root).with_suffix("")
        parts = relative.parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        name = ".".join((settings["package"], *parts))
        if name in units:
            raise ValueError(f"Architectural module collision {name}: {units[name][0]} and {path}")
        units[name] = (path, ast.parse(content, filename=str(path)))
    if not units:
        raise ValueError("Architectural source scope is empty")
    return units


def collect_architectural_import_bindings(tree):
    """Resolve dynamic import callees from lexical bindings in one parsed file."""
    bound_calls = {}

    def collect_architectural_scope_bindings(scope):
        bindings = {}

        def bind_architectural_scope_name(name, kind):
            bindings.setdefault(name, set()).add(kind)

        def inspect_architectural_scope_node(node):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not scope:
                bind_architectural_scope_name(node.name, None)
                return
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bind_architectural_scope_name(
                        alias.asname or alias.name.partition(".")[0],
                        ARCHITECTURAL_IMPORT_MODULE_BINDING if alias.name == ARCHITECTURAL_IMPORTLIB_MODULE else None,
                    )
                return
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    bind_architectural_scope_name(
                        alias.asname or alias.name,
                        ARCHITECTURAL_IMPORT_FUNCTION_BINDING
                        if node.module == ARCHITECTURAL_IMPORTLIB_MODULE
                        and alias.name == ARCHITECTURAL_IMPORT_MODULE_FUNCTION else None,
                    )
                return
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                bind_architectural_scope_name(node.id, None)
            if isinstance(node, ast.arg):
                bind_architectural_scope_name(node.arg, None)
            for child in ast.iter_child_nodes(node):
                inspect_architectural_scope_node(child)

        for statement in scope.body:
            inspect_architectural_scope_node(statement)
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inspect_architectural_scope_node(scope.args)
        return bindings

    def visit_architectural_binding_scope(scope, inherited):
        current = {**inherited, **collect_architectural_scope_bindings(scope)}

        def walk_architectural_binding_node(node):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not scope:
                visit_architectural_binding_scope(node, current)
                return
            if isinstance(node, ast.Call):
                callee = node.func
                if isinstance(callee, ast.Name):
                    kind = current.get(
                        callee.id,
                        {ARCHITECTURAL_BUILTIN_IMPORT_BINDING}
                        if callee.id == ARCHITECTURAL_BUILTIN_IMPORT_FUNCTION else set(),
                    )
                    bound_calls[id(node)] = kind in (
                        {ARCHITECTURAL_IMPORT_FUNCTION_BINDING}, {ARCHITECTURAL_BUILTIN_IMPORT_BINDING},
                    )
                elif isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name):
                    bound_calls[id(node)] = (
                        callee.attr == ARCHITECTURAL_IMPORT_MODULE_FUNCTION
                        and current.get(callee.value.id) == {ARCHITECTURAL_IMPORT_MODULE_BINDING}
                    )
            for child in ast.iter_child_nodes(node):
                walk_architectural_binding_node(child)

        for statement in scope.body:
            walk_architectural_binding_node(statement)

    visit_architectural_binding_scope(tree, {})
    return bound_calls


def read_architectural_dynamic_import_call(node, *, bound_calls=None):
    """Return a bound dynamic import call with its target and package expressions."""
    if not isinstance(node, ast.Call):
        return False, None, None
    callee = node.func
    recognized = bound_calls.get(id(node), False) if bound_calls is not None else (
        isinstance(callee, ast.Name) and callee.id in {"import_module", "__import__"}
        or isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name)
        and callee.value.id == "importlib" and callee.attr == "import_module"
    )
    if not recognized:
        return False, None, None
    name_node = node.args[0] if node.args else next(
        (keyword.value for keyword in node.keywords if keyword.arg == "name"), None,
    )
    package_node = node.args[1] if len(node.args) > 1 else next(
        (keyword.value for keyword in node.keywords if keyword.arg == "package"), None,
    )
    return True, name_node, package_node


def resolve_architectural_dynamic_import_target(node, *, package, root_package, bound_calls=None):
    """Resolve a literal package dynamic import, leaving semantic expressions unresolved."""
    recognized, name_node, package_node = read_architectural_dynamic_import_call(node, bound_calls=bound_calls)
    if not recognized or not isinstance(name_node, ast.Constant) or not isinstance(name_node.value, str):
        return None
    target = name_node.value
    package_name = package if isinstance(package_node, ast.Name) and package_node.id == "__package__" else None
    if isinstance(package_node, ast.Constant) and isinstance(package_node.value, str):
        package_name = package_node.value
    if target.startswith(".") and package_name:
        target = importlib.util.resolve_name(target, package_name)
    return target if target == root_package or target.startswith(root_package + ".") else None


def architectural_dynamic_import_is_unresolved(node, *, package, root_package):
    """Identify package-anchored dynamic imports whose target AST is not literal."""
    recognized, name_node, package_node = read_architectural_dynamic_import_call(node)
    if not recognized or name_node is None or isinstance(name_node, ast.Constant) and isinstance(name_node.value, str):
        return False
    anchored_package = (
        isinstance(package_node, ast.Name) and package_node.id == "__package__"
        or isinstance(package_node, ast.Constant) and package_node.value in {package, root_package}
    )
    literal_fragments = (
        part.value for part in ast.walk(name_node)
        if isinstance(part, ast.Constant) and isinstance(part.value, str)
    )
    return anchored_package or any(
        fragment == root_package or fragment.startswith(root_package + ".") for fragment in literal_fragments
    )


def resolve_architectural_import_candidates(node, *, package, root_package, known_modules, bound_calls=None):
    """Return the module each name of one import node refers to: one entry per imported name."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        base = importlib.util.resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
        if not base:
            return []
        imported_modules = (base + "." + alias.name for alias in node.names)
        return [imported_module if imported_module in known_modules else base for imported_module in imported_modules]
    target = resolve_architectural_dynamic_import_target(
        node, package=package, root_package=root_package, bound_calls=bound_calls,
    )
    return [target] if target else []


def collect_architectural_import_edges(units, legacy_modules=()):
    """Resolve absolute and relative Python imports, including deferred imports."""
    edges = {name: set() for name in units}
    legacy_modules = set(legacy_modules)
    known_modules = legacy_modules.union(units)
    root_package = min(units, key=lambda candidate: (candidate.count("."), len(candidate))).split(".")[0]
    for name, (path, tree) in units.items():
        package = name if path.stem == "__init__" else name.rpartition(".")[0]
        bound_calls = collect_architectural_import_bindings(tree)
        for node in ast.walk(tree):
            candidates = resolve_architectural_import_candidates(
                node, package=package, root_package=root_package, known_modules=known_modules, bound_calls=bound_calls,
            )
            for candidate in candidates:
                if candidate in legacy_modules:
                    edges.setdefault(candidate, set())
                if candidate in edges and candidate != name:
                    edges[name].add(candidate)
                elif candidate == name and isinstance(node, ast.Import):
                    edges[name].add(candidate)
    return edges


def dump_architectural_import_target(target):
    """Keep dynamic-import identities stable across AST dump versions."""
    show_empty = {"show_empty": True} if "show_empty" in inspect.signature(ast.dump).parameters else {}
    return ast.dump(target, annotate_fields=True, include_attributes=False, **show_empty)


class ArchitecturalDynamicImportVisitor(ast.NodeVisitor):
    """Collect identities and current locations of unresolved imports in lexical scopes."""

    def __init__(self, relative_path, package, root_package):
        self.relative_path = relative_path
        self.package = package
        self.root_package = root_package
        self.scope = []
        self.ordinals = {}
        self.findings = {}

    def visit_FunctionDef(self, node):
        self.visit_architectural_scope(node)

    def visit_AsyncFunctionDef(self, node):
        self.visit_architectural_scope(node)

    def visit_ClassDef(self, node):
        self.visit_architectural_scope(node)

    def visit_architectural_scope(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_Call(self, node):
        if architectural_dynamic_import_is_unresolved(
            node, package=self.package, root_package=self.root_package,
        ):
            target = node.args[0] if node.args else next(
                keyword.value for keyword in node.keywords if keyword.arg == "name"
            )
            scope = ".".join(self.scope) or "<module>"
            expression = dump_architectural_import_target(target)
            key = (scope, expression)
            ordinal = self.ordinals.get(key, 0) + 1
            self.ordinals[key] = ordinal
            identity = json.dumps([self.relative_path, scope, expression, ordinal], ensure_ascii=True)
            self.findings[identity] = f"{self.relative_path}:{node.lineno}"
        self.generic_visit(node)


def collect_unresolved_architectural_dynamic_imports(units, root):
    """Map stable identities to current locations for unresolved package imports."""
    root = Path(root).resolve()
    root_package = min(units, key=lambda candidate: (candidate.count("."), len(candidate))).split(".")[0]
    findings = {}
    for name, (path, tree) in units.items():
        package = name if path.stem == "__init__" else name.rpartition(".")[0]
        visitor = ArchitecturalDynamicImportVisitor(path.resolve().relative_to(root).as_posix(), package, root_package)
        visitor.visit(tree)
        findings.update(visitor.findings)
    return findings


def describe_unreviewed_architectural_dynamic_imports(dynamic_imports, recorded):
    """Describe new identities using their current source locations."""
    return [
        f"unreviewed dynamic package import: {dynamic_imports[identity]}"
        for identity in sorted(dynamic_imports.keys() - recorded)
    ]


def find_architectural_import_cycles(edges):
    """Return deterministic strongly connected components, without runtime imports."""
    index = {}
    low = {}
    stack = []
    active = set()
    components = []

    def visit_architectural_import_vertex(vertex):
        index[vertex] = low[vertex] = len(index)
        stack.append(vertex)
        active.add(vertex)
        for target in sorted(edges[vertex]):
            if target not in index:
                visit_architectural_import_vertex(target)
                low[vertex] = min(low[vertex], low[target])
            elif target in active:
                low[vertex] = min(low[vertex], index[target])
        if low[vertex] == index[vertex]:
            component = []
            while True:
                target = stack.pop()
                active.remove(target)
                component.append(target)
                if target == vertex:
                    break
            if len(component) > 1 or vertex in edges[vertex]:
                components.append(sorted(component))

    for vertex in sorted(edges):
        if vertex not in index:
            visit_architectural_import_vertex(vertex)
    return sorted(components)


def measure_architectural_cycle_magnitude(edges):
    """Measure the largest cyclic component and all intra-component edges."""
    components = find_architectural_import_cycles(edges)
    cyclic_edges = {
        (owner, target)
        for component in components
        for owner in component
        for target in edges[owner]
        if target in component
    }
    return {
        "components": components,
        "cyclic_edges": cyclic_edges,
        "largest_scc_size": max(map(len, components), default=0),
        "cyclic_edge_count": len(cyclic_edges),
    }


def collapse_architectural_shim_edges(edges, shim_map):
    """Merge legacy and current module names into one logical import graph."""
    collapsed_edges = {}
    for source, targets in edges.items():
        logical_source = shim_map.get(source, source)
        collapsed_edges.setdefault(logical_source, set())
        for target in targets:
            logical_target = shim_map.get(target, target)
            collapsed_edges.setdefault(logical_target, set())
            collapsed_edges[logical_source].add(logical_target)
    return collapsed_edges


def measure_architectural_cyclic_edge_ratchet(edges, recorded_edges, shim_map):
    """Compare cyclic edges in the canonical current-module namespace."""
    logical_magnitude = measure_architectural_cycle_magnitude(
        collapse_architectural_shim_edges(edges, shim_map)
    )
    normalized_recorded_edges = {
        (shim_map.get(source, source), shim_map.get(target, target))
        for source, target in recorded_edges
    }
    return {
        "magnitude": logical_magnitude,
        "recorded_edges": normalized_recorded_edges,
        "violations": logical_magnitude["cyclic_edges"] - normalized_recorded_edges,
    }


def resolve_architectural_layer_contract(edges, contract, package, shim_map):
    """Resolve declared foundations to current modules and validate layer scope."""
    foundations = {
        shim_map.get(module, module)
        for module in contract["independent_foundations"]
    }
    applications = {
        module for module in set(edges) - foundations - {package}
        if not any(foundation.startswith(module + ".") for foundation in foundations)
    }
    applications = {
        module for module in applications
        if not any(module.startswith(parent + ".") for parent in applications)
    }
    if not foundations <= set(edges) or not applications:
        raise ValueError("Layer contract scope is missing a declared foundation or application layer")
    return foundations, applications


def regenerate_architectural_cycle_magnitude_baseline(root):
    """Explicitly tighten cycle-magnitude ceilings to the current measurement."""
    root = Path(root).resolve()
    settings = load_architectural_fitness_baseline(root)
    units = collect_architectural_source_units(root, settings)
    registry = load_architectural_context_registry(root)
    shim_map = architectural_legacy_shim_table(registry)
    edges = collect_architectural_import_edges(units, legacy_modules=shim_map)
    magnitude = measure_architectural_cycle_magnitude(collapse_architectural_shim_edges(edges, shim_map))
    dynamic_imports = sorted(collect_unresolved_architectural_dynamic_imports(units, root))
    measured_ceilings = {
        ARCHITECTURAL_LARGEST_SCC_CEILING_KEY: magnitude["largest_scc_size"],
        ARCHITECTURAL_CYCLIC_EDGE_CEILING_KEY: magnitude["cyclic_edge_count"],
    }
    existing_ceilings = {key: settings.get(key) for key in measured_ceilings}
    recorded_dynamic_imports = settings.get(ARCHITECTURAL_DYNAMIC_IMPORT_BASELINE_KEY)
    dynamic_imports_tighten = recorded_dynamic_imports is None or set(dynamic_imports) < set(recorded_dynamic_imports)
    ceilings_tighten = any(
        existing_ceilings[key] is None or measured_ceilings[key] < existing_ceilings[key]
        for key in measured_ceilings
    )
    if not ceilings_tighten and not dynamic_imports_tighten:
        return {"updated": False, **measured_ceilings, "dynamic_imports": dynamic_imports}
    baseline_path = root / ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / ARCHITECTURAL_BASELINE_RESOURCE

    def tighten_architectural_cycle_magnitude_baseline(data):
        for key, measurement in measured_ceilings.items():
            recorded = data.get(key)
            if recorded is None or measurement < recorded:
                data[key] = measurement
        recorded = data.get(ARCHITECTURAL_DYNAMIC_IMPORT_BASELINE_KEY)
        if recorded is None or set(dynamic_imports) < set(recorded):
            data[ARCHITECTURAL_DYNAMIC_IMPORT_BASELINE_KEY] = dynamic_imports

    config.update_json(
        baseline_path,
        tighten_architectural_cycle_magnitude_baseline,
        reason="architectural cycle magnitude ratchet regeneration",
        keep_backups=0,
        required=True,
    )
    return {"updated": True, **measured_ceilings, "dynamic_imports": dynamic_imports}


def regenerate_architectural_legacy_shim_count_baseline(
    root, reviewed_justification=None, reviewed_justification_key=None,
):
    """Record shim debt, requiring explicit review only when its ceiling rises."""
    root = Path(root).resolve()
    settings = load_architectural_fitness_baseline(root)
    registry = load_architectural_context_registry(root)
    measured_count = len(registry.get(ARCHITECTURAL_LEGACY_SHIM_REGISTRY_KEY, ()))
    recorded_count = settings.get(ARCHITECTURAL_LEGACY_SHIM_COUNT_CEILING_KEY)
    if recorded_count == measured_count:
        return {"updated": False, "legacy_shim_count": measured_count}
    raising = recorded_count is not None and measured_count > recorded_count
    if raising:
        require_architectural_reviewed_justification(
            settings, reviewed_justification, reviewed_justification_key,
            action="raise legacy shim debt", subject="legacy shim",
        )
    baseline_path = root / ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / ARCHITECTURAL_BASELINE_RESOURCE

    def record_architectural_legacy_shim_count(data):
        data[ARCHITECTURAL_LEGACY_SHIM_COUNT_CEILING_KEY] = measured_count
        if raising:
            data[reviewed_justification_key] = reviewed_justification

    config.update_json(
        baseline_path,
        record_architectural_legacy_shim_count,
        reason="architectural legacy shim debt ratchet regeneration",
        keep_backups=0,
        required=True,
    )
    return {"updated": True, "legacy_shim_count": measured_count}


def measure_architectural_complexity(root, settings):
    """Measure radon CC maxima and MI per file, rather than inventing grade bars."""
    from radon.complexity import add_inner_blocks, cc_visit
    from radon.metrics import mi_visit

    measurements = {}
    for path, _ in collect_architectural_source_units(root, settings).values():
        present, source = read_architectural_listed_file(path, Path.read_text)
        if not present:
            continue
        blocks = add_inner_blocks(cc_visit(source))
        measurements[path.relative_to(root).as_posix()] = {
            "max_cc": max((block.complexity for block in blocks), default=0),
            "mi": mi_visit(source, multi=True),
        }
    return measurements


def select_architectural_interpreter_baseline(settings):
    """Require measurements from this exact Python minor tokenizer version."""
    interpreter = ".".join(map(str, sys.version_info[:2]))
    if interpreter not in settings["complexity"]["measured_python_minors"]:
        raise ValueError(f"Python {interpreter} is not a declared measured complexity minor")
    recorded = settings["complexity"]["interpreters"].get(interpreter)
    if recorded is None:
        raise ValueError(f"No reviewed architectural complexity baseline for Python {interpreter}")
    return recorded


# Radon derives the maintainability index with logarithms, and two platforms' math libraries can
# disagree in its last digits for identical source. Any real change moves it by far more than this.
ARCHITECTURAL_MAINTAINABILITY_ROUNDING_TOLERANCE = 1e-9


def architectural_complexity_metrics_regress(current_metrics, stored_metrics):
    """Return whether measured complexity is absent or worse than its reviewed ratchet."""
    return (
        stored_metrics is None
        or current_metrics["max_cc"] > stored_metrics["max_cc"]
        or current_metrics["mi"] < stored_metrics["mi"] - ARCHITECTURAL_MAINTAINABILITY_ROUNDING_TOLERANCE
    )


@contextlib.contextmanager
def locked_architectural_fact_directory(directory):
    """Serialize staging and orphan cleanup without persistent lock files."""
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def clean_architectural_fact_staging(directory):
    """Remove abandoned staging files while excluding active writers."""
    with locked_architectural_fact_directory(directory):
        for temporary in directory.glob(ARCHITECTURAL_FACT_STAGING_PREFIX + "*"):
            if temporary.is_file():
                temporary.unlink()


def write_architectural_complexity_fact(package, path, value):
    """Replace one fact atomically without the shared baseline's backup."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_architectural_fact_directory(path.parent):
        temporary = path.parent / (ARCHITECTURAL_FACT_STAGING_PREFIX + uuid.uuid4().hex)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, ARCHITECTURAL_FACT_STAGING_MODE)
        try:
            with os.fdopen(descriptor, "w") as stream:
                stream.write(json.dumps(value, indent=2) + "\n")
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()


def write_architectural_complexity_review(package, path, value):
    """Publish a complete immutable review without replacing another writer's note."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_architectural_fact_directory(path.parent):
        temporary = path.parent / (ARCHITECTURAL_FACT_STAGING_PREFIX + uuid.uuid4().hex)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, ARCHITECTURAL_FACT_STAGING_MODE)
        try:
            with os.fdopen(descriptor, "w") as stream:
                stream.write(json.dumps(value, indent=2) + "\n")
            try:
                os.link(temporary, path)
            except FileExistsError as error:
                if json.loads(path.read_text()) != value:
                    raise ValueError(f"The justification key already records a different update: {path.stem}") from error
        finally:
            if temporary.exists():
                temporary.unlink()


def architectural_complexity_fork_parents(transactions, minor, source, current):
    """Find reviewed divergent branches that share an ancestor with the current fact."""
    changes = [change for _, review in transactions if review["minor"] == minor
               for name, change in review["records"].items() if name == source]

    def reachable_architectural_metrics(start):
        reached = [start]
        for candidate in reached:
            for change in changes:
                if (candidate in [change["old"], *change.get("merge_parents", [])]
                        and change["new"] not in reached):
                    reached.append(change["new"])
        return reached

    parents = []
    for change in changes:
        branch = change["new"]
        if branch == current or current in reachable_architectural_metrics(branch):
            continue
        if any(current in reachable_architectural_metrics(ancestor["old"])
               and branch in reachable_architectural_metrics(ancestor["old"])
               for ancestor in changes):
            if branch not in parents:
                parents.append(branch)
    return parents


def collect_architectural_complexity_review_transactions(reviews):
    """Read available review transactions after listing their fact directory."""
    transactions = []
    for path in sorted(reviews.glob("*")):
        present, content = read_architectural_listed_file(path, Path.read_text)
        if present:
            transactions.append((path, json.loads(content)))
    return transactions


def regenerate_architectural_complexity_baseline(root, justification=None, justification_key=None, *, reconcile_source=None,
                                                reconcile_files=None):
    """Record only this interpreter's measured regressions after explicit review."""
    root = Path(root).resolve()
    facts = root / ARCHITECTURAL_FACT_RELATIVE_ROOT
    if reconcile_source is not None and reconcile_files is None:
        raise ValueError("Reconciliation requires an explicit file selection")
    if reconcile_files is not None:
        if reconcile_source is None:
            raise ValueError("A reconciliation file selection requires a source")
        reconcile_files = set(reconcile_files)
        for source in reconcile_files:
            validate_architectural_source_identity(source)
    if reconcile_source is not None:
        if not isinstance(justification, str) or not justification.strip():
            raise ValueError("A non-empty justification is required for reconciliation")
        if (not isinstance(justification_key, str)
                or not justification_key.startswith(ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX)
                or justification_key == ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX
                or Path(justification_key).name != justification_key):
            raise ValueError("The justification key must start with 'reviewed_'")
        source_root = Path(reconcile_source).resolve()
        if source_root == root:
            raise ValueError("Reconciliation source must differ from the target")
        source_settings = load_architectural_fitness_baseline(source_root)
        source_facts = source_root / ARCHITECTURAL_FACT_RELATIVE_ROOT
        directories = (ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY, ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY)
        if any(not (source_facts / name).is_dir() for name in directories):
            raise ValueError("Reconciliation source is missing complexity fact directories")
        source_recorded = select_architectural_interpreter_baseline(source_settings)
        source_measured = measure_architectural_complexity(root, source_settings)
        minor = ".".join(map(str, sys.version_info[:2]))
        for source in source_recorded["files"].keys() - source_measured.keys():
            if reconcile_files is not None and source not in reconcile_files:
                continue
            if not architectural_complexity_record_path(source_facts, minor, source).is_file():
                raise ValueError(f"Cannot remove inline architectural complexity record: {source}")
        for name in directories:
            source_directory = source_facts / name
            target_directory = facts / name
            if target_directory.exists():
                shutil.rmtree(target_directory)
            shutil.copytree(source_directory, target_directory)
    for name in ARCHITECTURAL_FACT_DIRECTORIES:
        fact_directory = facts / name
        if fact_directory.exists():
            for directory in (fact_directory, *(path for path in fact_directory.rglob("*") if path.is_dir())):
                clean_architectural_fact_staging(directory)
    settings = load_architectural_fitness_baseline(root, allow_incomplete=True)
    recorded = select_architectural_interpreter_baseline(settings)
    measured_files = measure_architectural_complexity(root, settings)
    updated_files = {
        name: metrics
        for name, metrics in measured_files.items()
        if (metrics != recorded["files"].get(name) if reconcile_source is not None
            else architectural_complexity_metrics_regress(metrics, recorded["files"].get(name)))
    }
    if reconcile_source is not None:
        updated_files.update({name: None for name in recorded["files"] if name not in measured_files})
    if reconcile_files is not None:
        updated_files = {name: metrics for name, metrics in updated_files.items() if name in reconcile_files}
    for source, metrics in updated_files.items():
        if metrics is None and not architectural_complexity_record_path(
            facts, ".".join(map(str, sys.version_info[:2])), source
        ).is_file():
            raise ValueError(f"Cannot remove inline architectural complexity record: {source}")
    recorded_justification = settings["complexity"].get(justification_key)
    if recorded_justification is not None and recorded_justification != justification:
        raise ValueError(f"The justification key already records a different review: {justification_key}")
    package = root / ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
    minor = ".".join(map(str, sys.version_info[:2]))
    facts = root / ARCHITECTURAL_FACT_RELATIVE_ROOT
    reviews = facts / ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY
    transactions = collect_architectural_complexity_review_transactions(reviews)
    transactions = [(path, value) for path, value in transactions if isinstance(value, dict)]
    review_path = reviews / (str(justification_key) + ARCHITECTURAL_JSON_SUFFIX)
    previous = next((value for path, value in transactions if path == review_path), None)
    merge_parents = {}
    if previous is None:
        for source, current in recorded["files"].items():
            if reconcile_files is not None and source not in reconcile_files:
                continue
            parents = architectural_complexity_fork_parents(transactions, minor, source, current)
            if parents and source in measured_files:
                merge_parents[source] = parents
                updated_files[source] = measured_files[source]
    proposed = {source: {"old": recorded["files"].get(source), "new": metrics,
                         **({"merge_parents": merge_parents[source]} if source in merge_parents else {})}
                for source, metrics in updated_files.items()}
    if merge_parents or (previous and any(change.get("merge_parents") for change in previous["records"].values())):
        import copy
        prospective = copy.deepcopy(settings["complexity"])
        recovery = previous["records"] if previous else proposed
        prospective_files = prospective["interpreters"][minor]["files"]
        for source, change in recovery.items():
            if change["new"] is None:
                prospective_files.pop(source, None)
            else:
                prospective_files[source] = change["new"]
        verify_architectural_review_transactions(
            prospective, transactions if previous else transactions + [(review_path, {"minor": minor, "records": proposed})]
        )
    else:
        verify_architectural_review_transactions(settings["complexity"], transactions, ignore_path=review_path)
    if previous is not None:
        if (previous["minor"] != minor or set(updated_files) - set(previous["records"])
                or any(measured_files.get(source) != change["new"] for source, change in previous["records"].items())):
            raise ValueError(f"The justification key already records a different update: {justification_key}")
        updated_files = {source: change["new"] for source, change in previous["records"].items()
                         if recorded["files"].get(source) != change["new"]}
    if not updated_files:
        return {"updated_files": (), "justification_key": None, "measured_extremes": recorded["measured_extremes"]}
    if not isinstance(justification, str) or not justification.strip():
        raise ValueError("A non-empty justification is required to record complexity regressions")
    if (
        not isinstance(justification_key, str)
        or not justification_key.startswith(ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX)
        or justification_key == ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX
        or Path(justification_key).name != justification_key
    ):
        raise ValueError("The justification key must start with 'reviewed_'")
    if recorded_justification is not None and previous is None:
        raise ValueError(f"The justification key already records a different update: {justification_key}")
    if previous is None:
        review = {"justification": justification, "minor": minor, "records": proposed}
        write_architectural_complexity_review(package, review_path, review)
    for source, metrics in updated_files.items():
        path = architectural_complexity_record_path(facts, minor, source)
        if metrics is None:
            path.unlink(missing_ok=True)
            recorded["files"].pop(source, None)
        else:
            write_architectural_complexity_fact(package, path, metrics)
            recorded["files"][source] = metrics
    regenerated_extremes = {
        "max_cc": max(metrics["max_cc"] for metrics in recorded["files"].values()),
        "mi": min(metrics["mi"] for metrics in recorded["files"].values()),
    }
    return {
        "updated_files": tuple(sorted(updated_files)),
        "justification_key": justification_key,
        "measured_extremes": regenerated_extremes,
    }


def measure_architectural_duplication(root, settings):
    """Count pylint symilar duplicate lines using its complete package comparison."""
    from pylint.checkers.symilar import Symilar

    detector = Symilar(**settings["duplication_options"])
    for path, _ in collect_architectural_source_units(root, settings).values():
        present, content = read_architectural_listed_file(path, Path.read_text)
        if not present:
            continue
        detector.append_stream(path.relative_to(root).as_posix(), io.StringIO(content))
    groups = detector._compute_sims()
    return {
        "duplicate_lines": sum(lines * (len(locations) - 1) for lines, locations in groups),
        "groups": len(groups),
    }


def architectural_dead_symbol_identity(tree, item):
    """Resolve a Vulture finding to its unambiguous lexical symbol."""
    candidates = set()

    def visit_architectural_dead_node(node, scope=()):
        is_scope = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        name = getattr(node, "name", getattr(node, "id", getattr(node, "arg", None)))
        if name == item.name and getattr(node, "lineno", None) == item.first_lineno:
            candidates.add(".".join((*scope, name)))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.lineno == item.first_lineno:
            for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
                             node.args.vararg, node.args.kwarg):
                if argument is not None and argument.arg == item.name:
                    candidates.add(".".join((*scope, node.name, argument.arg)))
        nested_scope = (*scope, node.name) if is_scope else scope
        for child in ast.iter_child_nodes(node):
            visit_architectural_dead_node(child, nested_scope)

    visit_architectural_dead_node(tree)
    if len(candidates) != 1:
        raise ValueError(f"Cannot uniquely resolve Vulture finding {item.filename}:{item.first_lineno}: {item.message}")
    return candidates.pop()


def collect_architectural_dead_findings(root, settings):
    """Run Vulture and key each finding by path, lexical symbol and message kind."""
    from vulture import Vulture

    analyzer = Vulture()
    trees = {}
    for path, tree in collect_architectural_source_units(root, settings).values():
        present, content = read_architectural_listed_file(path, Path.read_text)
        if not present:
            continue
        analyzer.scan(content, filename=str(path))
        trees[str(path)] = tree
    findings = []
    for item in analyzer.get_unused_code(min_confidence=settings["dead_confidence"]):
        kind, separator, name = item.message.partition(" '")
        if not separator or name != item.name + "'":
            raise ValueError(f"Cannot identify Vulture message kind: {item.message}")
        findings.append((Path(item.filename).relative_to(root).as_posix(),
                         architectural_dead_symbol_identity(trees[str(item.filename)], item), kind))
    if len(findings) != len(set(findings)):
        raise ValueError("Duplicate Vulture symbol identities")
    return sorted(findings)


def evaluate_architectural_dead_reviews(root, settings):
    """Reject both unreviewed findings and obsolete reviewed exceptions."""
    findings = collect_architectural_dead_findings(root, settings)
    rows = settings["dead_allowlist"]
    allowed = {(row["path"], row["qualified_name"], row["kind"]) for row in rows if row.get("reason")}
    if len(allowed) != len(rows):
        raise ValueError("Duplicate or unreasoned dead-code exceptions")
    violations = ([f"Unreviewed: {finding}" for finding in sorted(set(findings) - allowed)]
                  + [f"Stale exception: {finding}" for finding in sorted(allowed - set(findings))])
    detail = f"Vulture {settings['dead_confidence']}% certainty: {len(findings)} findings; {len(allowed)} individually reviewed compatibility exceptions"
    return violations, detail


def collect_architectural_scan_units(root, scan_root):
    """Parse every Python file beneath one scan root; a file that cannot be parsed is reported, never skipped."""
    if Path(scan_root).is_absolute() or ".." in Path(scan_root).parts:
        raise ValueError(f"Invalid architectural scan root: {scan_root}")
    parsed = {}
    unparseable = []
    for path in list_architectural_source_files(root / scan_root, ARCHITECTURAL_PYTHON_SOURCE_SUFFIX):
        relative = path.relative_to(root).as_posix()
        try:
            present, content = read_architectural_listed_file(path, Path.read_bytes)
            if not present:
                continue
            parsed[relative] = (path, ast.parse(content, filename=str(path)))
        except (SyntaxError, ValueError, RecursionError) as error:
            unparseable.append(f"{relative}: cannot parse: {error}")
    if not parsed and not unparseable:
        raise ValueError(f"Architectural scan root holds no Python files: {scan_root}")
    return parsed, unparseable


def open_architectural_structure_scope():
    """Start one scan root's measurement: a weight per identity, where each was seen, and what was unreadable."""
    return {
        **{channel: {} for channel in ARCHITECTURAL_STRUCTURE_CHANNEL_LABELS},
        "located": {channel: {} for channel in ARCHITECTURAL_STRUCTURE_CHANNEL_LABELS},
        "unparseable": [],
        "examined": 0,
    }


def record_architectural_structure_finding(scope, channel, identity, place):
    """Add one occurrence to an identity's weight and keep where it was seen."""
    scope[channel][identity] = scope[channel].get(identity, 0) + 1
    scope["located"][channel].setdefault(identity, []).append(place)


def architectural_unevaluated_import_identity(file, node):
    """Identify an unresolved import by file and source expression, independent of line movement."""
    return f"{file}: {ast.unparse(node)}"


def read_architectural_string_literal(node):
    """Return a node's value when it is a string literal, else None."""
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def architectural_legacy_module_named_by(module_name, shim_map):
    """Return the shim-table module that a written module name is, or lies beneath."""
    parts = module_name.split(".")
    prefixes = (".".join(parts[:end]) for end in range(len(parts), 0, -1))
    return next((prefix for prefix in prefixes if prefix in shim_map), None)


def architectural_relative_import_exists_beside(path, node, alias):
    """Whether a relative import in a file outside the package names a module that exists beside that file."""
    if node.level > len(path.parents):
        return False
    target = path.parents[node.level - 1].joinpath(*(node.module or alias.name).split("."))
    return target.is_dir() or target.with_suffix(ARCHITECTURAL_PYTHON_SOURCE_SUFFIX).is_file()


def read_architectural_legacy_import_node(node, *, path, package, root_package, shim_map, bound_calls):
    """Return the shim-table modules one import node names, and each reason it could not be evaluated."""
    recognized, name_node, package_node = read_architectural_dynamic_import_call(node, bound_calls=bound_calls)
    if recognized:
        written = read_architectural_string_literal(name_node)
        anchored = bool(read_architectural_string_literal(package_node)) or (
            isinstance(package_node, ast.Name) and package_node.id == "__package__" and package is not None
        )
        if written is None:
            return [], ["dynamic import whose target is computed at run time"]
        if written.startswith(".") and not anchored:
            return [], [f"dynamic relative import of {written} with no package to resolve it against"]
    elif isinstance(node, ast.ImportFrom) and node.level and package is None:
        return [], [
            f"relative import of {alias.name}: the file is outside the package and no such module is beside it"
            for alias in node.names if not architectural_relative_import_exists_beside(path, node, alias)
        ]
    candidates = resolve_architectural_import_candidates(
        node, package=package, root_package=root_package, known_modules=shim_map, bound_calls=bound_calls,
    )
    named = (architectural_legacy_module_named_by(candidate, shim_map) for candidate in candidates)
    return [legacy for legacy in named if legacy], []


def measure_architectural_legacy_name_imports(root, settings, scan_roots):
    """Count, per file, each imported name written through a module name only the legacy shim table keeps alive."""
    shim_map = architectural_legacy_shim_table(load_architectural_context_registry(root))
    package_root = root / settings["source_root"]
    measurement = {}
    for scan_root in scan_roots:
        scope = measurement[scan_root] = open_architectural_structure_scope()
        parsed, scope["unparseable"] = collect_architectural_scan_units(root, scan_root)
        scope["examined"] = len(parsed)
        for relative, (path, tree) in parsed.items():
            bound_calls = collect_architectural_import_bindings(tree)
            package = None
            if path.is_relative_to(package_root):
                package = ".".join((settings["package"], *path.parent.relative_to(package_root).parts))
            for node in ast.walk(tree):
                named, reasons = read_architectural_legacy_import_node(
                    node, path=path, package=package, root_package=settings["package"], shim_map=shim_map,
                    bound_calls=bound_calls,
                )
                for legacy in named:
                    record_architectural_structure_finding(
                        scope, ARCHITECTURAL_STRUCTURE_COUNTED_KEY, relative,
                        f"line {node.lineno}: {legacy} (now {shim_map[legacy]})",
                    )
                for reason in reasons:
                    record_architectural_structure_finding(
                        scope, ARCHITECTURAL_STRUCTURE_UNEVALUATED_KEY,
                        architectural_unevaluated_import_identity(relative, node), f"line {node.lineno}: {reason}",
                    )
    return measurement


def resolve_architectural_layer_bounds(tag):
    """Parse a declared layer tag, ``L<n>`` or the range ``L<n>-L<m>``, into its lowest and highest layer."""
    parts = tag.split(ARCHITECTURAL_LAYER_RANGE_SEPARATOR) if isinstance(tag, str) else []
    numbers = [part.removeprefix(ARCHITECTURAL_LAYER_TAG_PREFIX) for part in parts]
    well_formed = (
        len(parts) in (1, 2)
        and all(part.startswith(ARCHITECTURAL_LAYER_TAG_PREFIX) for part in parts)
        and all(number.isascii() and number.isdecimal() for number in numbers)
        and int(numbers[0]) <= int(numbers[-1])
    )
    if not well_formed:
        raise ValueError(f"Invalid declared layer: {tag!r}")
    return int(numbers[0]), int(numbers[-1])


def compare_architectural_layer_order(source_context, target_context, layers):
    """Place one import against the declared layer order: wrong way, not decidable, or in order."""
    if source_context is not None and source_context == target_context:
        return None, ""
    if source_context not in layers or target_context not in layers:
        return ARCHITECTURAL_STRUCTURE_UNEVALUATED_KEY, (
            f"{source_context or 'a module outside every context'} imports "
            f"{target_context or 'a module outside every context'}: no declared layer on one side"
        )
    (source_tag, (source_low, source_high)), (target_tag, (target_low, target_high)) = (
        layers[source_context], layers[target_context],
    )
    relation = f"{source_context} {source_tag} imports {target_context} {target_tag}"
    if source_high < target_low:
        return ARCHITECTURAL_STRUCTURE_COUNTED_KEY, relation
    if source_low < target_high:
        return ARCHITECTURAL_STRUCTURE_UNEVALUATED_KEY, (
            relation + ": the order depends on which end of a declared layer range applies"
        )
    return None, ""


def require_architectural_package_scope(settings, scan_roots):
    """Reject scan roots other than the declared package for a count only the package can answer."""
    if tuple(scan_roots) != (settings["source_root"],):
        raise ValueError(
            f"This structure count is measured over {settings['source_root']} only, not {list(scan_roots)}"
        )


def measure_architectural_wrong_way_layer_imports(root, settings, scan_roots):
    """Count imported names whose importing module's declared layer is below the imported module's."""
    require_architectural_package_scope(settings, scan_roots)
    registry = load_architectural_context_registry(root)
    units = collect_architectural_source_units(root, settings)
    shim_map = architectural_legacy_shim_table(registry)
    module_context, _ = map_architectural_modules_to_contexts(registry)
    layers = {
        context["id"]: (
            context[ARCHITECTURAL_CONTEXT_LAYER_KEY],
            resolve_architectural_layer_bounds(context[ARCHITECTURAL_CONTEXT_LAYER_KEY]),
        )
        for context in registry["contexts"] if ARCHITECTURAL_CONTEXT_LAYER_KEY in context
    }
    known_modules = set(shim_map).union(units)
    root_package = settings["package"]
    scope = open_architectural_structure_scope()
    scope["examined"] = len(units)
    for name, (path, tree) in units.items():
        package = name if path.stem == "__init__" else name.rpartition(".")[0]
        place = path.relative_to(root).as_posix()
        bound_calls = collect_architectural_import_bindings(tree)
        for node in ast.walk(tree):
            recognized, name_node, _ = read_architectural_dynamic_import_call(node, bound_calls=bound_calls)
            if recognized and read_architectural_string_literal(name_node) is None:
                record_architectural_structure_finding(
                    scope, ARCHITECTURAL_STRUCTURE_UNEVALUATED_KEY,
                    name + ARCHITECTURAL_IMPORT_EDGE_SEPARATOR + ARCHITECTURAL_COMPUTED_IMPORT_TARGET
                    + ": " + ast.unparse(node),
                    f"{place}:{node.lineno}",
                )
                continue
            for candidate in resolve_architectural_import_candidates(
                node, package=package, root_package=root_package, known_modules=known_modules, bound_calls=bound_calls,
            ):
                target = shim_map.get(candidate, candidate)
                if target == name or target != root_package and not target.startswith(root_package + "."):
                    continue
                channel, relation = compare_architectural_layer_order(
                    module_context.get(name), module_context.get(target), layers,
                )
                if channel:
                    record_architectural_structure_finding(
                        scope, channel, name + ARCHITECTURAL_IMPORT_EDGE_SEPARATOR + target,
                        f"{place}:{node.lineno} ({relation})",
                    )
    return {scan_roots[0]: scope}


def measure_architectural_package_source_files(root, settings, scan_roots):
    """Count the Python source files of the declared package."""
    require_architectural_package_scope(settings, scan_roots)
    scope = open_architectural_structure_scope()
    for path, _ in collect_architectural_source_units(root, settings).values():
        scope[ARCHITECTURAL_STRUCTURE_COUNTED_KEY][path.relative_to(root).as_posix()] = 1
    scope["examined"] = len(scope[ARCHITECTURAL_STRUCTURE_COUNTED_KEY])
    return {scan_roots[0]: scope}


ARCHITECTURAL_STRUCTURE_COUNT_MEASURES = {
    "legacy_name_imports": measure_architectural_legacy_name_imports,
    "wrong_way_layer_imports": measure_architectural_wrong_way_layer_imports,
    "package_source_files": measure_architectural_package_source_files,
}


def measure_architectural_structure_count(root, settings, count_name, scan_roots=()):
    """Measure one structure count over the package, its recorded scan roots and any newly named ones."""
    recorded = settings.get(ARCHITECTURAL_STRUCTURE_COUNT_BASELINE_KEY, {}).get(count_name, {})
    scopes = tuple(dict.fromkeys((settings["source_root"], *recorded, *scan_roots)))
    return ARCHITECTURAL_STRUCTURE_COUNT_MEASURES[count_name](Path(root).resolve(), settings, scopes)


def compare_architectural_structure_count(measured, recorded):
    """Compare each scan root's totals with its record and name every identity behind a rise."""
    comparison = {
        "rises": {channel: [] for channel in ARCHITECTURAL_STRUCTURE_CHANNEL_LABELS},
        "lowerable": [],
        "totals": {},
    }
    for scope, measurement in measured.items():
        if scope not in recorded:
            raise ValueError(f"The recorded structure count has no scan root {scope}")
        for channel, label in ARCHITECTURAL_STRUCTURE_CHANNEL_LABELS.items():
            now, was = measurement[channel], recorded[scope][channel]
            total, ceiling = sum(now.values()), sum(was.values())
            comparison["totals"][scope, channel] = (total, ceiling)
            new_identities = [(identity, weight) for identity, weight in sorted(now.items())
                              if weight > was.get(identity, 0)]
            if total > ceiling or channel == ARCHITECTURAL_STRUCTURE_UNEVALUATED_KEY and new_identities:
                relation = "exceeds" if total > ceiling else "contains new identities against"
                comparison["rises"][channel].append(f"{scope}: {total} {label} {relation} {ceiling} recorded")
                comparison["rises"][channel].extend(
                    "; ".join((
                        f"{identity}: {weight} {label}, {was.get(identity, 0)} recorded",
                        *measurement["located"][channel].get(identity, ()),
                    ))
                    for identity, weight in new_identities
                )
            elif total < ceiling:
                comparison["lowerable"].append(f"{scope} ({total} {label} < {ceiling})")
    return comparison


def evaluate_architectural_structure_count(root, settings, count_name):
    """Hold one structure count to its record: a rise fails; a new item that cannot be evaluated is unreviewed."""
    recorded = settings.get(ARCHITECTURAL_STRUCTURE_COUNT_BASELINE_KEY, {}).get(count_name)
    if not recorded:
        raise ValueError(
            f"No recorded baseline for structure count {count_name}; "
            "record it with regenerate_architectural_structure_count_baseline"
        )
    measured = measure_architectural_structure_count(root, settings, count_name)
    comparison = compare_architectural_structure_count(measured, recorded)
    unparseable = [failure for measurement in measured.values() for failure in measurement["unparseable"]]
    violations = unparseable + comparison["rises"][ARCHITECTURAL_STRUCTURE_COUNTED_KEY]
    unevaluated = comparison["rises"][ARCHITECTURAL_STRUCTURE_UNEVALUATED_KEY]
    totals = comparison["totals"]
    summary = "; ".join(
        f"{scope}: {totals[scope, ARCHITECTURAL_STRUCTURE_COUNTED_KEY][0]} measured, "
        f"{totals[scope, ARCHITECTURAL_STRUCTURE_COUNTED_KEY][1]} recorded, "
        f"{totals[scope, ARCHITECTURAL_STRUCTURE_UNEVALUATED_KEY][0]} could not be evaluated "
        f"({totals[scope, ARCHITECTURAL_STRUCTURE_UNEVALUATED_KEY][1]} recorded), "
        f"{measurement['examined']} files examined"
        for scope, measurement in measured.items()
    )
    detail = (
        f"Structure count {count_name} may only go down. {summary}. "
        f"Files that could not be parsed: {len(unparseable)}. "
        f"The recorded baseline can be lowered for: {', '.join(comparison['lowerable']) or 'none'}."
    )
    status = "FAIL" if violations else "UNREVIEWED" if unevaluated else "PASS"
    return CapabilityReadinessEvidence(status, detail, tuple(violations + unevaluated) or (detail,))


def regenerate_architectural_structure_count_baseline(
    root, count_name, scan_roots=(), reviewed_justification=None, reviewed_justification_key=None,
):
    """Record one structure count as measured; afterwards write only when no counted total has risen."""
    root = Path(root).resolve()
    settings = load_architectural_fitness_baseline(root)
    recorded = settings.get(ARCHITECTURAL_STRUCTURE_COUNT_BASELINE_KEY, {}).get(count_name, {})
    measured = measure_architectural_structure_count(root, settings, count_name, scan_roots)
    unparseable = [failure for measurement in measured.values() for failure in measurement["unparseable"]]
    if unparseable:
        raise ValueError(f"A structure count is not recorded while files cannot be parsed: {unparseable}")
    comparison = compare_architectural_structure_count(
        {scope: measurement for scope, measurement in measured.items() if scope in recorded}, recorded,
    )
    measured_record = {
        scope: {
            channel: dict(sorted(measurement[channel].items()))
            for channel in ARCHITECTURAL_STRUCTURE_CHANNEL_LABELS
        }
        for scope, measurement in measured.items()
    }
    refused = comparison["rises"][ARCHITECTURAL_STRUCTURE_COUNTED_KEY]
    if refused or measured_record == recorded:
        return {"updated": False, "refused": refused, "record": measured_record}
    reviewing = bool(comparison["rises"][ARCHITECTURAL_STRUCTURE_UNEVALUATED_KEY])
    if reviewing:
        require_architectural_reviewed_justification(
            settings, reviewed_justification, reviewed_justification_key,
            action=f"record new items that could not be evaluated for {count_name}", subject="structure count",
        )
    baseline_path = root / ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / ARCHITECTURAL_BASELINE_RESOURCE

    def record_architectural_structure_count(data):
        data.setdefault(ARCHITECTURAL_STRUCTURE_COUNT_BASELINE_KEY, {})[count_name] = measured_record
        if reviewing:
            data[reviewed_justification_key] = reviewed_justification

    config.update_json(
        baseline_path, record_architectural_structure_count,
        reason="architectural structure count ratchet regeneration", keep_backups=0, required=True,
    )
    return {"updated": True, "refused": [], "record": measured_record}


def run_architectural_fitness_gate(*, context, invariant):
    """Execute a named architectural check with fail-closed dependency handling."""
    root = Path(context["repo_root"]).resolve()
    try:
        settings = load_architectural_fitness_baseline(root)
        violations = []
        detail = ""
        if invariant in {"cycles", "layers", "boundaries"}:
            units = collect_architectural_source_units(root, settings)
            registry = load_architectural_context_registry(root)
            shim_declarations = registry.get(ARCHITECTURAL_LEGACY_SHIM_REGISTRY_KEY, ())
            shim_map = architectural_legacy_shim_table(registry)
            edges = collect_architectural_import_edges(units, legacy_modules=shim_map)
            if invariant == "boundaries":
                measured, unassigned = measure_architectural_boundary_violations(edges, registry)
                recorded = {tuple(edge) for edge in settings[ARCHITECTURAL_BOUNDARY_BASELINE_KEY]}
                violations = sorted(set(measured) - recorded)
                detail = (
                    f"No-new cross-context non-surface import ratchet: {len(measured)} measured; "
                    f"{len(recorded)} recorded; {len(violations)} new; "
                    f"unreviewed context coverage edges={len(unassigned)}."
                )
            elif invariant == "cycles":
                physical_magnitude = measure_architectural_cycle_magnitude(edges)
                cyclic_ratchet = measure_architectural_cyclic_edge_ratchet(
                    edges,
                    {tuple(edge) for edge in settings["recorded_cyclic_edges"]},
                    shim_map,
                )
                logical_magnitude = cyclic_ratchet["magnitude"]
                components = logical_magnitude["components"]
                cyclic_edges = logical_magnitude["cyclic_edges"]
                violations = sorted(cyclic_ratchet["violations"])
                dynamic_imports = collect_unresolved_architectural_dynamic_imports(units, root)
                recorded_dynamic_imports = set(settings[ARCHITECTURAL_DYNAMIC_IMPORT_BASELINE_KEY])
                violations.extend(describe_unreviewed_architectural_dynamic_imports(
                    dynamic_imports, recorded_dynamic_imports,
                ))
                largest_scc_ceiling = settings[ARCHITECTURAL_LARGEST_SCC_CEILING_KEY]
                cyclic_edge_ceiling = settings[ARCHITECTURAL_CYCLIC_EDGE_CEILING_KEY]
                if logical_magnitude["largest_scc_size"] > largest_scc_ceiling:
                    violations.append(
                        f"largest_scc_size: {logical_magnitude['largest_scc_size']} exceeds {largest_scc_ceiling}"
                    )
                if logical_magnitude["cyclic_edge_count"] > cyclic_edge_ceiling:
                    violations.append(
                        f"cyclic_edge_count: {logical_magnitude['cyclic_edge_count']} exceeds {cyclic_edge_ceiling}"
                    )
                shim_count = len(shim_declarations)
                shim_count_ceiling = settings[ARCHITECTURAL_LEGACY_SHIM_COUNT_CEILING_KEY]
                if shim_count > shim_count_ceiling:
                    violations.append(f"legacy_shim_count: {shim_count} exceeds {shim_count_ceiling}")
                tightening = [
                    key for key, current, ceiling in (
                        ("largest_scc_size", logical_magnitude["largest_scc_size"], largest_scc_ceiling),
                        ("cyclic_edge_count", logical_magnitude["cyclic_edge_count"], cyclic_edge_ceiling),
                        ("legacy_shim_count", shim_count, shim_count_ceiling),
                    ) if current < ceiling
                ]
                detail = (
                    f"No-new-cyclic-import-edge ratchet: {len(edges)} modules; {len(components)} existing cyclic "
                    f"components; {len(cyclic_edges)} cyclic edges; {len(violations)} violations. "
                    f"Magnitude logical scc={logical_magnitude['largest_scc_size']} "
                    f"edges={logical_magnitude['cyclic_edge_count']}; "
                    f"physical scc={physical_magnitude['largest_scc_size']} "
                    f"edges={physical_magnitude['cyclic_edge_count']}; shims={shim_count}<={shim_count_ceiling}. "
                    f"Unresolved dynamic package imports={len(dynamic_imports)}; "
                    f"Explicit baseline tightening available for: {', '.join(tightening) or 'none'}. "
                    "Full no-cycles remains reviewed N/A."
                )
            else:
                contract = settings["layer_contract"]
                layer_edges = collapse_architectural_shim_edges(edges, shim_map)
                foundations, applications = resolve_architectural_layer_contract(
                    layer_edges, contract, settings["package"], shim_map,
                )
                for foundation in sorted(foundations):
                    violations.extend(f"Foundation {foundation} imports package module {target}"
                                      for target in sorted(layer_edges[foundation]))
                configuration = "\n".join((
                    "[importlinter]", f"root_package = {settings['package']}",
                    "[importlinter:contract:architectural-foundations]",
                    "name = Application above independently owned foundations",
                    "type = layers", "layers =",
                    "    " + " : ".join(sorted(applications)),
                    "    " + " | ".join(sorted(foundations)),
                ))
                with tempfile.TemporaryDirectory() as directory:
                    configuration_path = Path(directory) / ARCHITECTURAL_LAYER_CONFIGURATION_FILENAME
                    configuration_path.write_text(configuration)
                    environment = os.environ.copy()
                    environment["PYTHONPATH"] = str(root / settings["source_root"]).rsplit(os.sep, 1)[0]
                    linter_command = (
                        "import os, sys; "
                        "sys.path.insert(0, os.environ['PYTHONPATH']); "
                        f"root_package = {settings['package']!r}; "
                        "[sys.modules.pop(module_name) for module_name in tuple(sys.modules) "
                        "if module_name == root_package or module_name.startswith(root_package + '.')]; "
                        "from importlinter.cli import lint_imports_command; lint_imports_command()"
                    )
                    completed = subprocess.run(
                        [sys.executable, "-c", linter_command,
                         "--config", str(configuration_path), "--no-cache", "--no-logo"],
                        cwd=root, env=environment, text=True, capture_output=True, check=False,
                    )
                detail = contract["reason"] + "\n" + completed.stdout + completed.stderr
                if completed.returncode:
                    violations.append(detail)
        elif invariant == "new_code":
            measured = measure_architectural_toplevel_flat_modules(root, settings)
            recorded = set(settings[ARCHITECTURAL_LEGACY_FLAT_MODULE_BASELINE_KEY])
            violations = sorted(set(measured) - recorded)
            detail = (
                f"No-new top-level flat-module ratchet: {len(measured)} measured; "
                f"{len(recorded)} recorded; {len(violations)} new."
            )
        elif invariant == "complexity":
            interpreter = ".".join(map(str, sys.version_info[:2]))
            measured_minors = settings["complexity"]["measured_python_minors"]
            if interpreter not in measured_minors:
                return CapabilityReadinessEvidence(
                    "UNREVIEWED",
                    f"complexity baseline measured on {', '.join(measured_minors)}; running {interpreter} — unreviewed",
                )
            current = measure_architectural_complexity(root, settings)
            recorded = select_architectural_interpreter_baseline(settings)
            violations.extend(f"{name}: recorded complexity baseline has no source file" for name in sorted(set(recorded["files"]) - set(current)))
            for name, metrics in current.items():
                baseline = recorded["files"].get(name)
                if baseline is None:
                    violations.append(f"{name}: new source file needs an explicit reviewed measured complexity baseline")
                    continue
                if architectural_complexity_metrics_regress(metrics, baseline):
                    violations.append(f"{name}: {metrics} regresses {baseline}")
            detail = f"Radon per-file ratchet: {len(current)} files; measured worst CC {recorded['measured_extremes']['max_cc']}, MI {recorded['measured_extremes']['mi']}; new files require explicit measured review"
        elif invariant == "duplication":
            current = measure_architectural_duplication(root, settings)
            baseline = settings["duplication"]
            violations = [f"{key}: {value} exceeds {baseline[key]}" for key, value in current.items() if value > baseline[key]]
            detail = f"Pylint symilar measured {current}; ratchet {baseline}"
        elif invariant == "dead":
            violations, detail = evaluate_architectural_dead_reviews(root, settings)
        elif invariant == "types":
            targets = settings["type_scope"]
            with tempfile.TemporaryDirectory() as cache_directory:
                completed = subprocess.run(
                    [sys.executable, "-m", "mypy", "--follow-imports=skip", "--no-incremental",
                     "--cache-dir", cache_directory, *targets],
                    cwd=root, text=True, capture_output=True, check=False,
                )
            detail = completed.stdout + completed.stderr
            if completed.returncode not in (0, 1):
                return CapabilityReadinessEvidence("UNREVIEWED", f"ERROR: mypy tool crashed or could not run (exit {completed.returncode})", (detail,))
            if completed.returncode:
                violations.append(detail)
        elif invariant in ARCHITECTURAL_STRUCTURE_COUNT_MEASURES:
            return evaluate_architectural_structure_count(root, settings, invariant)
        else:
            raise ValueError(f"Unknown architectural invariant: {invariant}")
        return CapabilityReadinessEvidence("FAIL" if violations else "PASS", detail, tuple(map(str, violations)) or (detail,))
    except (ImportError, OSError, ValueError, SyntaxError, KeyError, TypeError) as error:
        return CapabilityReadinessEvidence("FAIL", f"Architectural {invariant} unavailable: {error}")
