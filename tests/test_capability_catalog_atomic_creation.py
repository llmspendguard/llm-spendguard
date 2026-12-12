"""Concurrent checkout catalog creation is atomic and stays outside the tree."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-catalog-atomic-creation-")
import os
from pathlib import Path
import sqlite3
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

from spendguard.interface import capability_catalog_connection as catalog_connection
from spendguard.interface import capability_sqlite_compiler as compiler
from spendguard.interface.capability_catalog_connection import CapabilityCatalogCacheError
from spendguard.interface.capability_catalog_regeneration import regenerate_capability_sqlite

CONCURRENT_CATALOG_PROCESS_COUNT = 2
CATALOG_BLOCKED_CHILD_PROGRAM = (
    "import sys; from pathlib import Path; from spendguard.store import configuration; "
    "configuration.active_spendguard_home = lambda: Path(sys.argv[1]); "
    "from spendguard.interface.capability_catalog_connection import open_capability_catalog; "
    "c = open_capability_catalog(); c.__enter__(); c.__exit__(None, None, None)"
)
CATALOG_CHILD_PROGRAM = (
    "from spendguard.interface.capability_catalog_connection import open_capability_catalog; "
    "c = open_capability_catalog(); c.__enter__(); c.__exit__(None, None, None)"
)

with tempfile.TemporaryDirectory(prefix="spendguard-agent-catalog-atomic-") as temporary:
    destination = Path(temporary) / "preserved.sqlite3"
    destination.write_bytes(b"prior catalog")
    def wrong_catalog(path):
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE compile_meta (key TEXT, value TEXT)")
            connection.execute("INSERT INTO compile_meta VALUES (?, ?)", ("source_content_hash", "wrong"))
    with patch.object(compiler, "compile_capability_sqlite", side_effect=wrong_catalog):
        try:
            regenerate_capability_sqlite(lambda path: catalog_connection.capability_compile_checked_cache(path, "expected"), destination)
        except CapabilityCatalogCacheError as error:
            assert "invalid source key" in str(error)
        else:
            raise AssertionError("wrong catalog key published")
    assert destination.read_bytes() == b"prior catalog"
    assert sorted(Path(temporary).iterdir()) == [destination]
    destination.unlink()
    for failure in (subprocess.CalledProcessError(1, "child", stderr="child failure"),
                    subprocess.TimeoutExpired("child", compiler.CAPABILITY_COMPILER_TIMEOUT_SECONDS, stderr=b"child timeout")):
        with patch.object(compiler.subprocess, "run", side_effect=failure) as child:
            try:
                regenerate_capability_sqlite(compiler.compile_capability_sqlite, destination)
            except compiler.CapabilityCatalogCompileError as error:
                assert (failure.stderr.decode() if isinstance(failure.stderr, bytes) else failure.stderr) in str(error)
            else:
                raise AssertionError("child failure was not translated")
            assert child.call_args.kwargs["timeout"] == compiler.CAPABILITY_COMPILER_TIMEOUT_SECONDS
        assert not destination.exists() and not list(Path(temporary).iterdir())
    environment = dict(os.environ, HOME=temporary, SPENDGUARD_HOME=temporary)
    environment.pop("SPENDGUARD_CAPABILITY_CATALOG_DIR", None)
    children = [subprocess.Popen([sys.executable, "-c", CATALOG_CHILD_PROGRAM], env=environment)
                for _ in range(CONCURRENT_CATALOG_PROCESS_COUNT)]
    assert all(child.wait() == 0 for child in children)
    catalogs = list(Path(temporary).rglob("*.sqlite3"))
    assert len(catalogs) == 1, catalogs
    with sqlite3.connect(f"{catalogs[0].as_uri()}?mode=ro&immutable=1", uri=True) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("SELECT COUNT(*) FROM capability").fetchone()[0] > 0
    assert sorted(catalogs[0].parent.iterdir()) == catalogs
    export_root = Path(temporary) / "source-export"
    shutil.copytree(Path(__file__).resolve().parents[1] / "src" / "spendguard", export_root / "spendguard",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    export_home = Path(temporary) / "export-home"
    export_home.mkdir()
    exported = subprocess.run([sys.executable, "-c", CATALOG_CHILD_PROGRAM], cwd=export_root,
                              env=dict(environment, SPENDGUARD_HOME=str(export_home), PYTHONPATH=str(export_root)),
                              capture_output=True, text=True)
    assert exported.returncode == 0, exported.stderr
    assert list(export_home.rglob("*.sqlite3")), "git-less export did not create a catalog"
    blocked = Path(temporary) / "blocked"
    blocked.write_text("not a directory")
    child = subprocess.run([sys.executable, "-c", CATALOG_BLOCKED_CHILD_PROGRAM, str(blocked)],
                           env=environment, capture_output=True, text=True)
    assert child.returncode != 0 and CapabilityCatalogCacheError.__name__ in child.stderr
    readonly = Path(temporary) / "readonly"
    readonly.mkdir()
    readonly.chmod(0o500)
    try:
        child = subprocess.run([sys.executable, "-c", CATALOG_BLOCKED_CHILD_PROGRAM, str(readonly)],
                               env=environment,
                               capture_output=True, text=True)
        assert child.returncode != 0 and CapabilityCatalogCacheError.__name__ in child.stderr
    finally:
        readonly.chmod(0o700)
print("capability catalog: concurrent cache valid; unwritable cache named")
