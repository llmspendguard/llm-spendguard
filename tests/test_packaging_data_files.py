"""Packaging guard — every RUNTIME data file that model_catalog.py reads must SHIP in the wheel.

THE DEFECT (through 0.11.3). `model_catalog.json` — the curated catalog SSOT that `model_catalog._load_records()`
reads at runtime (embed batch ceilings, curated capabilities / context / reasoning) — was NOT in
`[tool.setuptools.package-data]`; only `prices.json` + `py.typed` were. So on a `pip install`, the catalog file was
absent, `_load_records()` returned {}, and every curated accessor silently degraded to the litellm breadth / defaults.
Concretely the 0.11.3 per-provider embedding batch CLAMP was INERT for pip users (`embed_batch_ceiling` → None), with
no fallback because litellm carries no embedding batch-cap data. It worked only on editable/dev installs.

This pins that runtime data files in the package root and interface subtree are declared in package-data, including
interface resources read on import. Pure: reads pyproject + the dirs, no build.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-packaging-data-files-")
import os
import glob
import sys
import tarfile
import zipfile
import io
import tempfile
from _script_checks import record_script_check
from spendguard.analyze.assurance.architectural_fitness import (
    ARCHITECTURAL_FACT_RELATIVE_ROOT, ARCHITECTURAL_FACT_DIRECTORIES,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(REPO, "src", "spendguard")
DATA_EXT = (".json", ".jsonl", ".yaml", ".yml", ".csv", ".data")   # runtime data lives in these; .py ships by default
INTERFACE_DATA_DIR = "interface"
ARCHIVE_FACT_NAMES = ARCHITECTURAL_FACT_DIRECTORIES
ARCHIVE_GUARD_TEST = "tests/test_architectural_fitness_guards.py"
ARCHIVE_FIXTURE_WHEEL = "fixture.whl"
ARCHIVE_FIXTURE_SDIST = "fixture.tar.gz"
ARCHIVE_FIXTURE_ROOT = "fixture"
ARCHIVE_FIXTURE_PARTIAL = "partial.json"


def check_architectural_fact_archives(directory):
    """Ensure wheel facts are absent and a gate-capable sdist has all facts."""
    wheel, = glob.glob(os.path.join(directory, "*.whl"))
    sdist, = glob.glob(os.path.join(directory, "*.tar.gz"))
    with zipfile.ZipFile(wheel) as archive:
        assert not [name for name in archive.namelist() if any(part in name.split("/") for part in ARCHIVE_FACT_NAMES)]
    with tarfile.open(sdist) as archive:
        names = {name.partition("/")[2] for name in archive.getnames() if archive.getmember(name).isfile()}
    root = os.path.join(REPO, ARCHITECTURAL_FACT_RELATIVE_ROOT)
    expected = {os.path.relpath(path, REPO).replace(os.sep, "/") for path in glob.glob(os.path.join(root, "**", "*"), recursive=True)
                if os.path.isfile(path)}
    actual = {name for name in names if any(part in name.split("/") for part in ARCHIVE_FACT_NAMES)}
    guard_present = ARCHIVE_GUARD_TEST in names
    required = expected if guard_present else set()
    assert actual == required, f"sdist complexity facts differ: missing={required - actual}, extra={actual - required}"
    print(f"architectural fact archives: PASS ({'guard and complete facts' if guard_present else 'no guard and no facts'})")



def test_architectural_archive_requires_facts_exactly_with_guard():
    with tempfile.TemporaryDirectory() as directory:
        with zipfile.ZipFile(os.path.join(directory, ARCHIVE_FIXTURE_WHEEL), "w") as archive:
            archive.writestr("fixture", "")
        with tarfile.open(os.path.join(directory, ARCHIVE_FIXTURE_SDIST), "w:gz") as archive:
            member = tarfile.TarInfo(ARCHIVE_FIXTURE_ROOT + "/" + ARCHIVE_GUARD_TEST)
            archive.addfile(member, io.BytesIO())
        try:
            check_architectural_fact_archives(directory)
        except AssertionError as error:
            assert "missing" in str(error)
        else:
            raise AssertionError("sdist with guard but no facts was accepted")
        with tarfile.open(os.path.join(directory, ARCHIVE_FIXTURE_SDIST), "w:gz") as archive:
            member = tarfile.TarInfo("/".join((ARCHIVE_FIXTURE_ROOT, str(ARCHITECTURAL_FACT_RELATIVE_ROOT), ARCHIVE_FACT_NAMES[0], ARCHIVE_FIXTURE_PARTIAL)))
            archive.addfile(member, io.BytesIO())
        try:
            check_architectural_fact_archives(directory)
        except AssertionError as error:
            assert "extra" in str(error) and ARCHIVE_FIXTURE_PARTIAL in str(error)
        else:
            raise AssertionError("sdist with facts but no guard was accepted")
        with tarfile.open(os.path.join(directory, ARCHIVE_FIXTURE_SDIST), "w:gz"):
            pass
        check_architectural_fact_archives(directory)
        facts = [path for name in ARCHIVE_FACT_NAMES
                 for path in glob.glob(os.path.join(REPO, ARCHITECTURAL_FACT_RELATIVE_ROOT, name, "**", "*"), recursive=True)
                 if os.path.isfile(path)]
        assert facts, "fixture needs the complete repository fact set"
        for omitted, extra in ((facts[0], False), (None, False), (None, True)):
            with tarfile.open(os.path.join(directory, ARCHIVE_FIXTURE_SDIST), "w:gz") as archive:
                archive.addfile(tarfile.TarInfo(ARCHIVE_FIXTURE_ROOT + "/" + ARCHIVE_GUARD_TEST), io.BytesIO())
                for fact in facts:
                    if fact != omitted:
                        archive.add(fact, arcname=ARCHIVE_FIXTURE_ROOT + "/" + os.path.relpath(fact, REPO))
                if extra:
                    name = "/".join((ARCHIVE_FIXTURE_ROOT, str(ARCHITECTURAL_FACT_RELATIVE_ROOT),
                                     ARCHIVE_FACT_NAMES[0], ARCHIVE_FIXTURE_PARTIAL))
                    archive.addfile(tarfile.TarInfo(name), io.BytesIO())
            try:
                check_architectural_fact_archives(directory)
            except AssertionError as error:
                assert (omitted and "missing" in str(error)) or (extra and ARCHIVE_FIXTURE_PARTIAL in str(error)), error
            else:
                assert not omitted and not extra, "incomplete or extra facts were accepted"
        with tarfile.open(os.path.join(directory, ARCHIVE_FIXTURE_SDIST), "w:gz"):
            pass
        for fact_name in ARCHIVE_FACT_NAMES:
            with zipfile.ZipFile(os.path.join(directory, ARCHIVE_FIXTURE_WHEEL), "w") as archive:
                archive.writestr("/".join(("spendguard", fact_name, ARCHIVE_FIXTURE_PARTIAL)), "{}")
            try:
                check_architectural_fact_archives(directory)
            except AssertionError:
                pass
            else:
                raise AssertionError(f"wheel with {fact_name} was accepted")


def main():
    try:
        import tomllib
    except ModuleNotFoundError:
        print("SKIP test_packaging_data_files: tomllib needs Python 3.11+ (the release gate runs 3.11)")
        return 0

    fails = []

    with open(os.path.join(REPO, "pyproject.toml"), "rb") as fh:
        pp = tomllib.load(fh)
    shipped = set(((pp.get("tool", {}).get("setuptools", {}).get("package-data", {}) or {}).get("spendguard", [])))
    on_disk = sorted(f for f in os.listdir(PKG) if f.endswith(DATA_EXT))

    record_script_check(fails, "the package dir actually has data files to ship (sanity)", bool(on_disk), str(on_disk) if on_disk else "")
    record_script_check(fails, "model_catalog.json is declared in package-data (the 0.11.3 gap — clamp was inert on pip without it)",
       "store/reference_data/model_catalog.json" in shipped, str(sorted(shipped)) if sorted(shipped) else "")
    record_script_check(fails, "derived token-price artifact is absent from package and disk",
       "prices.json" not in shipped and "prices.json" not in on_disk)
    for f in on_disk:
        record_script_check(fails, f"every runtime data file ships: {f}", f in shipped, str(f"package-data={sorted(shipped)}") if f"package-data={sorted(shipped)}" else "")
    interface_data = sorted(os.path.relpath(os.path.join(directory, filename), PKG)
                            for directory, _, filenames in os.walk(os.path.join(PKG, INTERFACE_DATA_DIR))
                            for filename in filenames if filename.endswith(DATA_EXT))
    for resource in interface_data:
        record_script_check(fails, f"interface data ships: {resource}", resource in shipped,
                            f"package-data={sorted(shipped)}" if resource not in shipped else "")

    from setuptools import find_namespace_packages
    data_packages = tuple("spendguard." + name for name in ARCHITECTURAL_FACT_DIRECTORIES)
    discovery = dict(pp["tool"]["setuptools"]["packages"]["find"], where=os.path.join(REPO, "src"))
    discovered = find_namespace_packages(**discovery)
    record_script_check(fails, "complexity data directories are not packages",
                        not any(name == data or name.startswith(data + ".") for name in discovered for data in data_packages))
    fact_roots = [os.path.join(PKG, name) for name in ARCHITECTURAL_FACT_DIRECTORIES]
    selected = {path for pattern in shipped for path in glob.glob(os.path.join(PKG, pattern), recursive=True)
                if os.path.isfile(path) and any(os.path.commonpath((root, path)) == root for root in fact_roots)}
    record_script_check(fails, "package-data selects no checkout-only complexity facts", not selected, str(sorted(selected)))

    print(f"\n{'[FAIL]' if fails else 'OK'} test_packaging_data_files: {len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    test_architectural_archive_requires_facts_exactly_with_guard()
    result = main()
    if len(sys.argv) > 1:
        check_architectural_fact_archives(sys.argv[-1])
    sys.exit(result)
