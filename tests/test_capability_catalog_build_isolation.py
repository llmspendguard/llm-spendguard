"""Build the catalog with clean homes, no network, and no package bootstrap."""
import os
import shutil
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile

BUILD_ISOLATION_PROGRAM = r'''
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import types
import importlib.util

sys.path.insert(0, sys.argv[1])
import setuptools
setuptools.setup = lambda **kwargs: None
setup = runpy.run_path(sys.argv[2])
package_root = Path(sys.argv[3]).resolve()
executed = set()
def build_isolation_audit(event, arguments):
    if event == "exec":
        filename = Path(arguments[0].co_filename).resolve()
        if filename.is_relative_to(package_root):
            executed.add(str(filename.relative_to(package_root)))
    if event in ("socket.__new__", "socket.connect", "socket.bind", "socket.getaddrinfo"):
        raise AssertionError("network access attempted during catalog build")
sys.addaudithook(build_isolation_audit)
previous_bytecode_setting = sys.dont_write_bytecode
setup["_build_capability_package_artifact"](Path(sys.argv[4]))
assert sys.dont_write_bytecode == previous_bytecode_setting
try:
    setup["_build_capability_package_artifact"](Path(sys.argv[4]) / "unreachable")
except FileExistsError:
    pass
else:
    raise AssertionError("expected failure when destination parent is a file")
assert sys.dont_write_bytecode == previous_bytecode_setting
sys.dont_write_bytecode = True
setup["_build_capability_package_artifact"](Path(sys.argv[4]))
assert sys.dont_write_bytecode is True
build_package = Path(sys.argv[5])
source_file = build_package / "interface" / "capability_static_declarations.py"
source_file.write_text(source_file.read_text(encoding="utf-8") + "\n# Build-tree currency fixture.\n", encoding="utf-8")
setup["_build_capability_package_artifact"](Path(sys.argv[4]), build_package)
for name, directory in (("spendguard", build_package), ("spendguard.interface", build_package / "interface")):
    spec = importlib.util.spec_from_file_location(name, directory / "__init__.py", submodule_search_locations=[str(directory)])
    module = types.ModuleType(name)
    module.__spec__ = spec
    module.__path__ = [str(directory)]
    module.__file__ = str(directory / "__init__.py")
    sys.modules[name] = module
from spendguard.interface.capability_ast_source_extraction import capability_catalog_source_key
with sqlite3.connect(sys.argv[4]) as catalog:
    recorded = catalog.execute("SELECT value FROM compile_meta WHERE key = ?", ("source_content_hash",)).fetchone()[0]
assert recorded == capability_catalog_source_key(), "catalog key does not match build package"
for name in tuple(sys.modules):
    if name == "spendguard" or name.startswith("spendguard."):
        del sys.modules[name]
remaining = sorted(name for name in sys.modules if name == "spendguard" or name.startswith("spendguard."))
assert not remaining, remaining
compiler_support = {f"interface/{name}.py" for name in (
    "capability_ast_source_extraction", "capability_annotation_canonicalization", "capability_binding_resolution", "capability_catalog_regeneration",
    "capability_ast_signature_extraction", "capability_source_location", "capability_static_declarations",
    "capability_static_source_lookup",
    "capability_declaration_rows", "capability_signature_rows",
    "capability_sqlite_compiler", "capability_sqlite_values",
)}
assert executed <= compiler_support, executed - compiler_support
print("executed catalog compiler support:", ", ".join(sorted(executed)))
print("remaining spendguard modules:", remaining)
'''

repository_root = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory(prefix="spendguard-agent-build-isolation-") as temporary:
    temporary_root = Path(temporary)
    home = temporary_root / "home"
    spendguard_home = temporary_root / "spendguard_home"
    home.mkdir()
    spendguard_home.mkdir()
    source_checkout = temporary_root / "checkout"
    source_checkout.mkdir()
    shutil.copy2(repository_root / "setup.py", source_checkout / "setup.py")
    shutil.copy2(repository_root / ".gitignore", source_checkout / ".gitignore")
    shutil.copytree(repository_root / "src", source_checkout / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    build_package = temporary_root / "build-package" / "spendguard"
    shutil.copytree(source_checkout / "src" / "spendguard", build_package)
    subprocess.run(["git", "init", "-q", str(source_checkout)], check=True)
    status_command = ["git", "status", "--short", "--ignored", "--untracked-files=all"]
    before = subprocess.check_output(status_command, cwd=source_checkout, text=True)
    environment = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(spendguard_home))
    environment.pop("PYTHONDONTWRITEBYTECODE", None)
    child = subprocess.run(
        [sys.executable, "-I", "-S", "-c", BUILD_ISOLATION_PROGRAM,
         sysconfig.get_path("purelib"), str(source_checkout / "setup.py"),
         str(source_checkout / "src" / "spendguard"), str(temporary_root / "catalog.sqlite3"), str(build_package)],
        env=environment, text=True, capture_output=True, check=False,
    )
    assert child.returncode == 0, child.stderr
    after = subprocess.check_output(status_command, cwd=source_checkout, text=True)
    assert after == before, "build changed checkout status, including ignored files"
    assert not list(home.iterdir()), list(home.iterdir())
    assert not list(spendguard_home.iterdir()), list(spendguard_home.iterdir())
    print(child.stdout, end="")
    print("catalog build: network blocked; HOME and SPENDGUARD_HOME empty")
