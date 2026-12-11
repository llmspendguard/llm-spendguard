"""Compile packaged capability declarations and signatures into SQLite."""
# Python has already loaded this entry point before it can capture its source.
# Compare the executing code object with the captured bytes before using them:
# a replacement during interpreter startup must fail rather than mix versions.
# The captured program then snapshots the remaining files for hashing and use.
if __name__ == "__main__" and __package__ is None:
    import ast as _entry_ast
    import sys as _entry_sys
    from pathlib import Path as _EntryPath
    _entry_path = _EntryPath(__file__)
    _entry_bytes = _entry_path.read_bytes()
    if compile(_entry_bytes, str(_entry_path), "exec") != _entry_sys._getframe().f_code:
        raise RuntimeError("capability compiler entry changed during startup")
    _entry_tree = _entry_ast.parse(_entry_bytes, filename=str(_entry_path))
    _entry_assignment = next(node for node in _entry_tree.body if isinstance(node, _entry_ast.Assign)
                             and any(isinstance(target, _entry_ast.Name) and target.id == "CAPABILITY_COMPILER_LAUNCHER"
                                     for target in node.targets))
    exec(_entry_ast.literal_eval(_entry_assignment.value), {"compiler_path": _entry_path, "compiler_bytes": _entry_bytes})
    raise SystemExit

from importlib.resources import files
import sqlite3
import subprocess
import sys
from pathlib import Path

from .capability_ast_source_extraction import CAPABILITY_CLI_MANUAL_RESOURCE

CAPABILITY_SQLITE_SCHEMA_VERSION = 3
CAPABILITY_COMPILER_TIMEOUT_SECONDS = 300
CAPABILITY_SQLITE_SCHEMA = files(__package__).joinpath("capability_sqlite_schema.sql").read_text(encoding="utf-8")
CAPABILITY_SQLITE_WORKLIST_VIEWS = files(__package__).joinpath("capability_sqlite_worklists.sql").read_text(encoding="utf-8")


class CapabilityCatalogCompileError(RuntimeError):
    """The isolated catalog compiler failed or exceeded its deadline."""

CAPABILITY_COMPILER_LAUNCHER = r'''
import ast
from pathlib import Path
import sys
extraction_path = compiler_path.with_name("capability_ast_source_extraction.py")
extraction_bytes = extraction_path.read_bytes()
values_tree = ast.parse(compiler_path.with_name("capability_sqlite_values.py").read_bytes())
suffix_assignment = next(node for node in values_tree.body if isinstance(node, ast.Assign)
                         and any(isinstance(target, ast.Name) and target.id == "CAPABILITY_SOURCE_SUFFIXES"
                                 for target in node.targets))
suffixes = frozenset(ast.literal_eval(suffix_assignment.value.args[0]))
tree = ast.parse(compiler_bytes, filename=str(compiler_path))
assignment = next(node for node in tree.body if isinstance(node, ast.Assign)
                  and any(isinstance(target, ast.Name) and target.id == "CAPABILITY_COMPILER_SNAPSHOT_PROGRAM"
                          for target in node.targets))
exec(ast.literal_eval(assignment.value), {"compiler_path": compiler_path, "compiler_bytes": compiler_bytes,
                                         "extraction_path": extraction_path, "extraction_bytes": extraction_bytes,
                                         "suffixes": suffixes})
'''

CAPABILITY_COMPILER_SNAPSHOT_PROGRAM = r'''
import importlib.abc
import importlib.machinery
import importlib.util
from pathlib import Path
import sys
import tempfile
import types

source = Path(sys.argv[1])
destination = sys.argv[2]
with tempfile.TemporaryDirectory(prefix="spendguard-agent-compiler-snapshot-") as directory:
    package = Path(directory) / source.name
    contents = {}
    for original in sorted(source.rglob("*")):
        if original.is_file() and original.suffix in suffixes:
            relative = original.relative_to(source)
            content = (compiler_bytes if original == compiler_path else extraction_bytes
                       if original == extraction_path else original.read_bytes())
            target = package / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            contents[target] = content

    class SnapshotLoader(importlib.abc.SourceLoader):
        def __init__(self, path):
            self.path = path
        def get_filename(self, fullname):
            return str(self.path)
        def get_data(self, path):
            return contents[Path(path)]
        def get_code(self, fullname):
            return compile(contents[self.path], str(self.path), "exec")

    class SnapshotFinder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if not fullname.startswith(source.name + "."):
                return None
            relative = Path(*fullname.split(".")[1:])
            candidate = package / relative.with_suffix(".py")
            package_init = package / relative / "__init__.py"
            if candidate in contents:
                return importlib.util.spec_from_loader(fullname, SnapshotLoader(candidate))
            if package_init in contents:
                return importlib.util.spec_from_file_location(fullname, package_init,
                    loader=SnapshotLoader(package_init), submodule_search_locations=[str(package_init.parent)])
            return None

    for name, location in ((source.name, package), (source.name + ".interface", package / "interface")):
        spec = importlib.util.spec_from_file_location(name, location / "__init__.py",
            submodule_search_locations=[str(location)])
        module = types.ModuleType(name)
        module.__spec__ = spec
        module.__path__ = [str(location)]
        module.__file__ = str(location / "__init__.py")
        sys.modules[name] = module
    sys.meta_path.insert(0, SnapshotFinder())
    from spendguard.interface.capability_sqlite_compiler import capability_compile_snapshot
    capability_compile_snapshot(destination)
'''


def compile_capability_sqlite(destination, capabilities=None):
    """Compile a catalog in an isolated process from one immutable source snapshot.

    The child reads the current compiler and extraction sources before loading
    their snapshot program, then captures the remaining packaged inputs. The
    snapshot loader executes captured Python bytes and presents captured data
    to resource readers, so a long-running parent cannot compile new keys with
    compiler modules it imported before their source changed on disk.
    """
    if capabilities is not None:
        raise ValueError("custom in-memory capabilities cannot be compiled as source-keyed catalogs")
    capability_run_compiler_child(destination)


def capability_run_compiler_child(destination):
    """Bound the isolated child and retain diagnostics for either failure mode."""
    try:
        subprocess.run([sys.executable, "-I", "-S", str(Path(__file__).resolve()),
                        str(Path(__file__).resolve().parents[1]), str(destination)], check=True,
                       capture_output=True, text=True, timeout=CAPABILITY_COMPILER_TIMEOUT_SECONDS)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise CapabilityCatalogCompileError(f"capability catalog compilation failed: {exc}; stderr: {exc.stderr}") from exc
    capability_verify_compiled_disk_key(destination)


def capability_verify_compiled_disk_key(destination):
    """Reject a catalog whose captured sources no longer match the disk."""
    from .capability_ast_source_extraction import capability_catalog_source_key
    # Re-read the sources after the child exits, before the caller publishes.
    with sqlite3.connect(f"{Path(destination).resolve().as_uri()}?mode=ro&immutable=1", uri=True) as connection:
        row = connection.execute("SELECT value FROM compile_meta WHERE key = ?", ("source_content_hash",)).fetchone()
    if row != (capability_catalog_source_key(),):
        Path(destination).unlink(missing_ok=True)
        raise CapabilityCatalogCompileError("capability catalog source key changed during compilation")


def capability_compile_snapshot(destination):
    """Build using sources captured by the isolated snapshot interpreter."""
    from .capability_ast_source_extraction import capability_compiler_sources
    from .capability_core_classification import capability_write_compiled_catalog
    from .capability_ast_source_extraction import capability_catalog_source_key, capability_source_digest_and_rows
    from .capability_declaration_rows import capability_write_external_declarations

    from . import capability_binding_resolution, capability_static_source_lookup

    capability_binding_resolution.CAPABILITY_CACHE_SNAPSHOT = True
    capability_static_source_lookup.CAPABILITY_CACHE_STATIC_SNAPSHOT = True
    sources = capability_compiler_sources()
    digest, registry_rows = capability_source_digest_and_rows(sources)
    from .capability_ast_source_extraction import capability_compiler_records
    capabilities = capability_compiler_records(registry_rows)
    with sqlite3.connect(destination) as connection:
        connection.executescript(CAPABILITY_SQLITE_SCHEMA)
        connection.executescript(CAPABILITY_SQLITE_WORKLIST_VIEWS.format(manual_source=CAPABILITY_CLI_MANUAL_RESOURCE))
        capability_write_compiled_catalog(connection, capabilities, registry_rows, digest, sources)
        capability_write_external_declarations(connection, capabilities, sources)
        connection.executemany("INSERT INTO compile_meta VALUES (?, ?)", (("schema_version", str(CAPABILITY_SQLITE_SCHEMA_VERSION)), ("source_content_hash", capability_catalog_source_key(sources))))
    with sqlite3.connect(destination) as connection:
        connection.execute("VACUUM")


if __name__ == "__main__":
    from .capability_catalog_regeneration import regenerate_capability_sqlite
    regenerate_capability_sqlite(compile_capability_sqlite)
