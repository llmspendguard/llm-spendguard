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
import os
import glob
import sys
from _script_checks import record_script_check

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(REPO, "src", "spendguard")
DATA_EXT = (".json", ".jsonl", ".yaml", ".yml", ".csv", ".data")   # runtime data lives in these; .py ships by default
INTERFACE_DATA_DIR = "interface"
CONTEXT_ASSIGNMENT_DATA_DIR = "domain_context_assignments"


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

    records_root = os.path.join(PKG, "architectural_complexity_records")
    from setuptools import find_namespace_packages
    data_packages = ("spendguard.architectural_complexity_records", "spendguard.architectural_complexity_reviews",
                     "spendguard." + CONTEXT_ASSIGNMENT_DATA_DIR)
    discovery = dict(pp["tool"]["setuptools"]["packages"]["find"], where=os.path.join(REPO, "src"))
    discovered = find_namespace_packages(**discovery)
    record_script_check(fails, "complexity data directories are not packages",
                        not any(name == data or name.startswith(data + ".") for name in discovered for data in data_packages))
    records = {path for path in glob.glob(os.path.join(records_root, "**", "*"), recursive=True) if os.path.isfile(path)}
    selected = {path for pattern in shipped for path in glob.glob(os.path.join(PKG, pattern), recursive=True)
                if os.path.isfile(path) and os.path.commonpath((records_root, path)) == records_root}
    record_script_check(fails, "package-data selects every complexity record and no others", bool(records) and selected == records,
                        f"missing={sorted(records - selected)}, extra={sorted(selected - records)}" if selected != records else "")

    assignments_root = os.path.join(PKG, CONTEXT_ASSIGNMENT_DATA_DIR)
    assignments = {path for path in glob.glob(os.path.join(assignments_root, "**", "*"), recursive=True) if os.path.isfile(path)}
    selected_assignments = {path for pattern in shipped for path in glob.glob(os.path.join(PKG, pattern), recursive=True)
                            if os.path.isfile(path) and os.path.commonpath((assignments_root, path)) == assignments_root}
    record_script_check(fails, "package-data selects exactly the context assignments", bool(assignments) and selected_assignments == assignments,
                        f"missing={sorted(assignments - selected_assignments)}, extra={sorted(selected_assignments - assignments)}")

    print(f"\n{'[FAIL]' if fails else 'OK'} test_packaging_data_files: {len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
