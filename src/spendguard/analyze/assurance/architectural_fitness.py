"""Offline architectural fitness functions; measured bars and scope live in data."""

import ast
import contextlib
import fcntl
import importlib.util
import io
import json
import math
import os
from pathlib import Path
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
            record = json.loads(path.read_text())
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
            key = path.stem
            if path.name != key + ARCHITECTURAL_JSON_SUFFIX or not key.startswith(ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX):
                raise ValueError("invalid review key")
            value = json.loads(path.read_text())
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
    return {path for path in package.rglob("*.py")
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
        fact = json.loads(path.read_text())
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
        module, context_id = read_architectural_context_assignment(root, package, path, contexts, corpus)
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


def measure_architectural_boundary_violations(edges, registry):
    """Return cross-context non-surface edges and edges lacking complete context coverage."""
    shim_map = {
        declaration[ARCHITECTURAL_LEGACY_SHIM_MODULE_KEY]:
            declaration[ARCHITECTURAL_CURRENT_SHIM_MODULE_KEY]
        for declaration in registry.get(ARCHITECTURAL_LEGACY_SHIM_REGISTRY_KEY, ())
    }
    edges = collapse_architectural_shim_edges(edges, shim_map)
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
        path.name for path in package_root.glob("*.py")
        if path.name != "__init__.py"
    )


def regenerate_architectural_boundary_baseline(root, reviewed_justification=None, reviewed_justification_key=None):
    """Record measured boundaries, requiring review when new edges increase debt."""
    root = Path(root).resolve()
    settings = load_architectural_fitness_baseline(root)
    registry = load_architectural_context_registry(root)
    units = collect_architectural_source_units(root, settings)
    measured, unassigned = measure_architectural_boundary_violations(
        collect_architectural_import_edges(units, legacy_modules={
            declaration[ARCHITECTURAL_LEGACY_SHIM_MODULE_KEY]
            for declaration in registry.get(ARCHITECTURAL_LEGACY_SHIM_REGISTRY_KEY, ())
        }), registry,
    )
    recorded = {tuple(edge) for edge in settings.get(ARCHITECTURAL_BOUNDARY_BASELINE_KEY, ())}
    additions = set(measured) - recorded
    if recorded and not additions and not set(measured) < recorded:
        return {"updated": False, "violations": measured, "unassigned": unassigned}
    if additions:
        if not isinstance(reviewed_justification, str) or not reviewed_justification.strip():
            raise ValueError("A non-empty reviewed justification is required to record new boundary edges")
        if (not isinstance(reviewed_justification_key, str)
                or not reviewed_justification_key.startswith(ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX)
                or reviewed_justification_key == ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX):
            raise ValueError("The boundary justification key must start with 'reviewed_'")
        previous = settings.get(reviewed_justification_key)
        if previous is not None and previous != reviewed_justification:
            raise ValueError(f"The justification key already records a different review: {reviewed_justification_key}")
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
    for path in sorted(package_root.rglob("*.py")):
        relative = path.relative_to(package_root).with_suffix("")
        parts = relative.parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        name = ".".join((settings["package"], *parts))
        if name in units:
            raise ValueError(f"Architectural module collision {name}: {units[name][0]} and {path}")
        units[name] = (path, ast.parse(path.read_text(), filename=str(path)))
    if not units:
        raise ValueError("Architectural source scope is empty")
    return units


def resolve_architectural_dynamic_import_target(node, *, package, root_package):
    """Resolve a literal package dynamic import, leaving semantic expressions unresolved."""
    if not isinstance(node, ast.Call):
        return None
    callee = node.func
    recognized = (
        isinstance(callee, ast.Name) and callee.id in {"import_module", "__import__"}
        or isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name)
        and callee.value.id == "importlib" and callee.attr == "import_module"
    )
    if not recognized:
        return None
    name_node = node.args[0] if node.args else next(
        (keyword.value for keyword in node.keywords if keyword.arg == "name"), None,
    )
    if not isinstance(name_node, ast.Constant) or not isinstance(name_node.value, str):
        return None
    target = name_node.value
    package_node = node.args[1] if len(node.args) > 1 else next(
        (keyword.value for keyword in node.keywords if keyword.arg == "package"), None,
    )
    package_name = package if isinstance(package_node, ast.Name) and package_node.id == "__package__" else None
    if isinstance(package_node, ast.Constant) and isinstance(package_node.value, str):
        package_name = package_node.value
    if target.startswith(".") and package_name:
        target = importlib.util.resolve_name(target, package_name)
    elif package_name and target != root_package and not target.startswith(root_package + "."):
        target = package_name + "." + target
    return target if target == root_package or target.startswith(root_package + ".") else None


def architectural_dynamic_import_is_unresolved(node, *, package, root_package):
    """Identify package-anchored dynamic imports whose target AST is not literal."""
    if not isinstance(node, ast.Call):
        return False
    callee = node.func
    recognized = (
        isinstance(callee, ast.Name) and callee.id in {"import_module", "__import__"}
        or isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name)
        and callee.value.id == "importlib" and callee.attr == "import_module"
    )
    if not recognized:
        return False
    name_node = node.args[0] if node.args else next(
        (keyword.value for keyword in node.keywords if keyword.arg == "name"), None,
    )
    if name_node is None or isinstance(name_node, ast.Constant) and isinstance(name_node.value, str):
        return False
    package_node = node.args[1] if len(node.args) > 1 else next(
        (keyword.value for keyword in node.keywords if keyword.arg == "package"), None,
    )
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


def collect_architectural_import_edges(units, legacy_modules=()):
    """Resolve absolute and relative Python imports, including deferred imports."""
    edges = {name: set() for name in units}
    legacy_modules = set(legacy_modules)
    root_package = min(units, key=lambda candidate: (candidate.count("."), len(candidate))).split(".")[0]
    for name, (path, tree) in units.items():
        package = name if path.stem == "__init__" else name.rpartition(".")[0]
        for node in ast.walk(tree):
            candidates = []
            if isinstance(node, ast.Import):
                candidates.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = importlib.util.resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
                if base:
                    for alias in node.names:
                        imported_module = base + "." + alias.name
                        candidates.append(
                            imported_module
                            if imported_module in units or imported_module in legacy_modules
                            else base
                        )
            elif isinstance(node, ast.Call):
                target = resolve_architectural_dynamic_import_target(
                    node, package=package, root_package=root_package,
                )
                if target:
                    candidates.append(target)
            for candidate in candidates:
                if candidate in legacy_modules:
                    edges.setdefault(candidate, set())
                if candidate in edges and candidate != name:
                    edges[name].add(candidate)
                elif candidate == name and isinstance(node, ast.Import):
                    edges[name].add(candidate)
    return edges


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
            expression = ast.dump(target, annotate_fields=True, include_attributes=False)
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
    shim_map = {
        declaration[ARCHITECTURAL_LEGACY_SHIM_MODULE_KEY]: declaration[ARCHITECTURAL_CURRENT_SHIM_MODULE_KEY]
        for declaration in registry.get(ARCHITECTURAL_LEGACY_SHIM_REGISTRY_KEY, ())
    }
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
        if not isinstance(reviewed_justification, str) or not reviewed_justification.strip():
            raise ValueError("A non-empty reviewed justification is required to raise legacy shim debt")
        if (
            not isinstance(reviewed_justification_key, str)
            or not reviewed_justification_key.startswith(ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX)
            or reviewed_justification_key == ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX
        ):
            raise ValueError("The legacy shim justification key must start with 'reviewed_'")
        recorded_justification = settings.get(reviewed_justification_key)
        if recorded_justification is not None and recorded_justification != reviewed_justification:
            raise ValueError(
                f"The justification key already records a different review: {reviewed_justification_key}"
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
        source = path.read_text()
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


def architectural_complexity_metrics_regress(current_metrics, stored_metrics):
    """Return whether measured complexity is absent or worse than its reviewed ratchet."""
    return (
        stored_metrics is None
        or current_metrics["max_cc"] > stored_metrics["max_cc"]
        or current_metrics["mi"] < stored_metrics["mi"]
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
    transactions = [(path, json.loads(path.read_text())) for path in sorted(reviews.glob("*"))]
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
        detector.append_stream(path.relative_to(root).as_posix(), io.StringIO(path.read_text()))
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
        analyzer.scan(path.read_text(), filename=str(path))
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
            shim_map = {
                declaration[ARCHITECTURAL_LEGACY_SHIM_MODULE_KEY]:
                    declaration[ARCHITECTURAL_CURRENT_SHIM_MODULE_KEY]
                for declaration in shim_declarations
            }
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
        else:
            raise ValueError(f"Unknown architectural invariant: {invariant}")
        return CapabilityReadinessEvidence("FAIL" if violations else "PASS", detail, tuple(map(str, violations)) or (detail,))
    except (ImportError, OSError, ValueError, SyntaxError, KeyError, TypeError) as error:
        return CapabilityReadinessEvidence("FAIL", f"Architectural {invariant} unavailable: {error}")
