"""Audit the compiler child for application execution and network use."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-compiler-child-audit-")
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

CHILD_AUDIT_SUPPORT = frozenset(f"interface/{name}.py" for name in (
    "capability_ast_source_extraction", "capability_annotation_canonicalization",
    "capability_binding_resolution", "capability_catalog_regeneration", "capability_cli_projection_models",
    "capability_core_classification",
    "capability_rebinding_analysis",
    "capability_ast_signature_extraction", "capability_source_location",
    "capability_static_declarations", "capability_static_source_lookup",
    "capability_declaration_rows", "capability_signature_rows",
    "capability_sqlite_compiler", "capability_sqlite_values",
))
CHILD_AUDIT_INSERTION = '''
    import os
    allowed = frozenset({allowed!r})
    def child_execution_audit(event, arguments):
        if event == "exec":
            filename = Path(arguments[0].co_filename).resolve()
            if filename.is_relative_to(source.resolve()):
                raise AssertionError("unexpected original package execution")
            if filename.is_relative_to(package.resolve()):
                relative = str(filename.relative_to(package.resolve()))
                if relative not in allowed:
                    raise AssertionError("unexpected package execution: " + relative)
                with open(os.environ["SPENDGUARD_CHILD_AUDIT_FILE"], "a", encoding="utf-8") as audit:
                    audit.write(relative + "\\n")
        if event in ("socket.__new__", "socket.connect", "socket.bind", "socket.getaddrinfo"):
            raise AssertionError("network access attempted during child compilation")
    sys.addaudithook(child_execution_audit)
'''
CHILD_AUDIT_LAUNCH = '''
import importlib.util
from pathlib import Path
import sys
import types
package = Path(sys.argv[1])
for name, directory in (("spendguard", package), ("spendguard.interface", package / "interface")):
    module = types.ModuleType(name)
    module.__path__ = [str(directory)]
    module.__file__ = str(directory / "__init__.py")
    module.__spec__ = importlib.util.spec_from_file_location(name, module.__file__,
        submodule_search_locations=[str(directory)])
    sys.modules[name] = module
from spendguard.interface.capability_sqlite_compiler import compile_capability_sqlite
compile_capability_sqlite(sys.argv[2])
'''


def verify_capability_child_compilation_audit():
    source = Path(__file__).resolve().parents[1] / "src" / "spendguard"
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-child-audit-") as directory:
        root = Path(directory)
        package = root / source.name
        shutil.copytree(source, package, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        compiler = package / "interface" / "capability_sqlite_compiler.py"
        original = compiler.read_text(encoding="utf-8")
        marker = "    package = Path(directory) / source.name\n"
        assert original.count(marker) == 1
        instrumented = original.replace(marker, marker + CHILD_AUDIT_INSERTION.format(allowed=sorted(CHILD_AUDIT_SUPPORT)))
        compiler.write_text(instrumented, encoding="utf-8")
        audit_file = root / "executed.txt"
        environment = dict(os.environ, SPENDGUARD_CHILD_AUDIT_FILE=str(audit_file))
        command = [sys.executable, "-I", "-S", "-c", CHILD_AUDIT_LAUNCH, str(package), str(root / "catalog.sqlite3")]
        completed = subprocess.run(command, env=environment, capture_output=True, text=True, check=False)
        assert completed.returncode == 0, completed.stderr
        executed = set(audit_file.read_text(encoding="utf-8").splitlines())
        assert "interface/capability_sqlite_compiler.py" in executed
        assert executed <= CHILD_AUDIT_SUPPORT
        trigger = "    from .capability_ast_source_extraction import capability_compiler_sources\n"
        assert instrumented.count(trigger) == 1
        forbidden = '    exec(compile("pass", str(Path(__file__).with_name("capability_registry.py")), "exec"))\n'
        compiler.write_text(instrumented.replace(trigger, forbidden + trigger), encoding="utf-8")
        rejected = subprocess.run(command, env=environment, capture_output=True, text=True, check=False)
        assert rejected.returncode != 0 and "unexpected package execution" in rejected.stderr, rejected.stderr
        print(f"child audit: {len(executed)} compiler support modules; network blocked; forbidden execution rejected")


if __name__ == "__main__":
    verify_capability_child_compilation_audit()
