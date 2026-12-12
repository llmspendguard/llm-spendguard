"""The compiler executes the same source bytes named by its catalog key."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-compiler-snapshot-currency-")
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

SNAPSHOT_FIXTURE_PROGRAM = r'''
import importlib.util
from pathlib import Path
import sqlite3
import sys
import types

package = Path(sys.argv[1])
destination = Path(sys.argv[2])
for name, directory in (("spendguard", package), ("spendguard.interface", package / "interface")):
    module = types.ModuleType(name)
    module.__path__ = [str(directory)]
    module.__file__ = str(directory / "__init__.py")
    module.__spec__ = importlib.util.spec_from_file_location(name, module.__file__,
        submodule_search_locations=[str(directory)])
    sys.modules[name] = module
from spendguard.interface import capability_sqlite_compiler as compiler
from spendguard.interface.capability_ast_source_extraction import capability_catalog_source_key
path = package / "interface" / "capability_sqlite_compiler.py"
source = path.read_text(encoding="utf-8")
old = f"CAPABILITY_SQLITE_SCHEMA_VERSION = {compiler.CAPABILITY_SQLITE_SCHEMA_VERSION}"
new_version = compiler.CAPABILITY_SQLITE_SCHEMA_VERSION + 1
assert source.count(old) == 1
path.write_text(source.replace(old, f"CAPABILITY_SQLITE_SCHEMA_VERSION = {new_version}"), encoding="utf-8")
expected_key = capability_catalog_source_key()
compiler.compile_capability_sqlite(destination)
with sqlite3.connect(destination) as connection:
    metadata = dict(connection.execute("SELECT key, value FROM compile_meta"))
assert metadata["schema_version"] == str(new_version), metadata
assert metadata["source_content_hash"] == expected_key, metadata
destination.unlink()
original_run = compiler.subprocess.run
def change_after_child(*args, **kwargs):
    result = original_run(*args, **kwargs)
    path.write_text(path.read_text(encoding="utf-8") + "\n# changed after child\n", encoding="utf-8")
    return result
compiler.subprocess.run = change_after_child
try:
    compiler.compile_capability_sqlite(destination)
except compiler.CapabilityCatalogCompileError as error:
    assert "source key changed" in str(error), error
else:
    raise AssertionError("changed source accepted after child exit")
assert not destination.exists()
compiler.subprocess.run = original_run
source = path.read_text(encoding="utf-8")
marker = "CAPABILITY_COMPILER_LAUNCHER = r" + chr(39) * 3 + "\n"
assert source.count(marker) == 1
path.write_text(source.replace(marker, marker + 'raise RuntimeError("disk launcher executed")\n'), encoding="utf-8")
try:
    compiler.compile_capability_sqlite(destination)
except compiler.CapabilityCatalogCompileError as error:
    assert "disk launcher executed" in str(error), error
else:
    raise AssertionError("stale parent launcher ignored changed disk launcher")
assert not destination.exists()
print("compiler snapshot: new source and matching key")
'''


def verify_capability_compiler_snapshot_currency():
    """A parent with stale compiler code must compile the changed source."""
    source = Path(__file__).resolve().parents[1] / "src" / "spendguard"
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-snapshot-proof-") as directory:
        package = Path(directory) / source.name
        shutil.copytree(source, package, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        subprocess.run([sys.executable, "-I", "-S", "-c", SNAPSHOT_FIXTURE_PROGRAM,
                        str(package), str(Path(directory) / "catalog.sqlite3")], check=True)


if __name__ == "__main__":
    verify_capability_compiler_snapshot_currency()
