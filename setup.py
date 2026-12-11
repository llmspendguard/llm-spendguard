"""Build hook for generated package artifacts."""
import importlib.util
import pathlib
import os
import sys
import tempfile
import types

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist

REPOSITORY_ROOT = pathlib.Path(__file__).resolve().parent
CATALOG_BUILDER_PATH = REPOSITORY_ROOT / "scripts" / "catalog" / "build_catalog_db.py"
CATALOG_SEED_PATH = REPOSITORY_ROOT / "src" / "spendguard" / "store" / "reference_data" / "catalog_seed.sql"
CAPABILITY_PACKAGE_RELATIVE_PATH = pathlib.Path("spendguard") / "interface" / "capability_catalog.sqlite3"
CATALOG_PACKAGE_RELATIVE_PATH = pathlib.Path("spendguard") / "store" / "reference_data" / "catalog.sqlite"


def _load_catalog_builder():
    specification = importlib.util.spec_from_file_location("catalog_database_builder", CATALOG_BUILDER_PATH)
    if specification is None or specification.loader is None:
        raise RuntimeError(f"cannot load catalog builder from {CATALOG_BUILDER_PATH}")
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module.build_catalog_database


def _build_capability_package_artifact(destination, package_root=None):
    """Compile against the exact package tree that will contain the catalog."""
    if package_root is None:
        package_root = REPOSITORY_ROOT / "src" / "spendguard"
    previous_modules = {name: module for name, module in sys.modules.items()
                        if name == "spendguard" or name.startswith("spendguard.")}
    previous_bytecode_setting = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        for name in previous_modules:
            del sys.modules[name]
        for name, directory in (("spendguard", package_root),
                                ("spendguard.interface", package_root / "interface")):
            specification = importlib.util.spec_from_file_location(
                name, directory / "__init__.py", submodule_search_locations=[str(directory)])
            module = types.ModuleType(name)
            module.__spec__ = specification
            module.__path__ = [str(directory)]
            module.__file__ = str(directory / "__init__.py")
            sys.modules[name] = module
        from spendguard.interface.capability_sqlite_compiler import compile_capability_sqlite
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=destination.name, dir=destination.parent)
        os.close(descriptor)
        temporary_catalog = pathlib.Path(temporary)
        try:
            compile_capability_sqlite(temporary_catalog)
            os.replace(temporary_catalog, destination)
        finally:
            temporary_catalog.unlink(missing_ok=True)
    finally:
        sys.dont_write_bytecode = previous_bytecode_setting
        for name in tuple(sys.modules):
            if name == "spendguard" or name.startswith("spendguard."):
                del sys.modules[name]
        sys.modules.update(previous_modules)


class CapabilityCatalogSdist(sdist):
    """Include the generated catalog in the source distribution release tree."""

    def make_release_tree(self, base_dir, files):
        super().make_release_tree(base_dir, files)
        release_source = pathlib.Path(base_dir) / "src"
        _build_capability_package_artifact(release_source / CAPABILITY_PACKAGE_RELATIVE_PATH,
                                           release_source / "spendguard")


class CatalogBuildingBuildPy(build_py):
    """Build package files, then generate the SQLite artifact in the build tree."""

    def run(self):
        super().run()
        output_path = pathlib.Path(self.build_lib) / CATALOG_PACKAGE_RELATIVE_PATH
        _load_catalog_builder()(CATALOG_SEED_PATH, output_path)
        build_root = pathlib.Path(self.build_lib)
        _build_capability_package_artifact(build_root / CAPABILITY_PACKAGE_RELATIVE_PATH,
                                           build_root / "spendguard")


setup(cmdclass={"build_py": CatalogBuildingBuildPy, "sdist": CapabilityCatalogSdist})
