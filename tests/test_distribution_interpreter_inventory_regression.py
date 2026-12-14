"""The interpreter inventory ignores lazy bytecode, but catches installation changes."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-interpreter-inventory-regression-")
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from test_distribution_apply_spares_development_checkout import guard_distribution_running_interpreter_site

INVENTORY_LAZY_MODULE = "inventory_lazy_import_fixture"
INVENTORY_SOURCE_CONTENT = "value = 1\n"
INVENTORY_EDITED_CONTENT = "value = 2\n"
INVENTORY_IMPORT_COMMAND = "import importlib, sys; importlib.import_module(sys.argv[1])"
INVENTORY_SCRIPTS_DIRECTORY = "scripts"
INVENTORY_SITE_DIRECTORY = "site"
INVENTORY_CACHE_DIRECTORY = "__pycache__"
INVENTORY_MUTATIONS = (
    ("edited source", "package/module.py", "changed"),
    ("added pth", "fixture.pth", "added"),
    ("added metadata", "fixture.dist-info/METADATA", "added"),
    ("removed metadata", "removed.dist-info/METADATA", "removed"),
    ("added sitecustomize", "sitecustomize.py", "added"),
    ("source in cache", "__pycache__/unexpected.py", "added"),
    ("bytecode outside cache", "standalone.pyc", "added"),
)


def verify_interpreter_inventory_lazy_import_and_mutations():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        scripts = root / INVENTORY_SCRIPTS_DIRECTORY
        scripts.mkdir()
        site_root = root / INVENTORY_SITE_DIRECTORY
        site_root.mkdir()
        root = site_root
        module = root / (INVENTORY_LAZY_MODULE + ".py")
        module.write_text(INVENTORY_SOURCE_CONTENT)
        source = root / INVENTORY_MUTATIONS[0][1]
        source.parent.mkdir()
        source.write_text(INVENTORY_SOURCE_CONTENT)
        removed = root / INVENTORY_MUTATIONS[3][1]
        removed.parent.mkdir()
        removed.write_text(INVENTORY_SOURCE_CONTENT)
        environment = dict(os.environ, HOME=directory, SPENDGUARD_HOME=directory, PYTHONPATH=str(root))
        environment.pop("PYTHONDONTWRITEBYTECODE", None)
        with patch("site.getsitepackages", return_value=[str(root)]), \
             patch("sysconfig.get_path", return_value=str(scripts)):
            with guard_distribution_running_interpreter_site():
                subprocess.run([sys.executable, "-c", INVENTORY_IMPORT_COMMAND, INVENTORY_LAZY_MODULE],
                               env=environment, check=True)
                assert list((root / INVENTORY_CACHE_DIRECTORY).glob(INVENTORY_LAZY_MODULE + ".*.pyc"))
            print("PASS concurrent lazy import leaves inventory unchanged")
            for label, relative, kind in INVENTORY_MUTATIONS:
                path = root / relative
                try:
                    with guard_distribution_running_interpreter_site():
                        if kind == "changed":
                            path.write_text(INVENTORY_EDITED_CONTENT)
                        elif kind == "removed":
                            path.unlink()
                        else:
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.write_text(INVENTORY_SOURCE_CONTENT)
                except AssertionError as error:
                    assert kind in str(error) and relative in str(error), str(error)
                    print(f"PASS {label} detected: {kind} {relative}")
                else:
                    raise AssertionError(f"inventory missed {label}: {relative}")
            try:
                with guard_distribution_running_interpreter_site():
                    (scripts / INVENTORY_LAZY_MODULE).write_text(INVENTORY_SOURCE_CONTENT)
            except AssertionError as error:
                assert "added" in str(error) and str(scripts / INVENTORY_LAZY_MODULE) in str(error)
                print("PASS added interpreter script detected")
            else:
                raise AssertionError("inventory missed added interpreter script")


if __name__ == "__main__":
    verify_interpreter_inventory_lazy_import_and_mutations()
