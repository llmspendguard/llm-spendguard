"""Start-up loads a bounded, shrinking set of package files, and never the deferred platform homes.

Test selection attributes every imported source file to a test, so each file loaded by a bare
``import spendguard`` selects nearly the whole suite when it changes. Counts are exact and measured in fresh
interpreters; lower a ceiling when a change removes files from start-up, never raise one.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-start-up-module-count-")

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from spendguard.platform.setup import _sitecustomize_hook_source

START_UP_PROBE_DEADLINE_S = 120
START_UP_SOURCE_FILE_CEILINGS = {"package_import": 170, "gate_hook": 170}
START_UP_FORBIDDEN_MODULES = frozenset({
    "spendguard.analyze.assurance.consumer_audit",
    "spendguard.interface.mcp_descriptor_controls",
    "spendguard.interface.mcp_fd_lifecycle",
    "spendguard.platform.distribution",
    "spendguard.platform.distribution_daemon",
    "spendguard.platform.distribution_daemon_consumers",
    "spendguard.platform.distribution_user_site",
    "spendguard.platform.home_reclaim",
    "spendguard.platform.launchd_labels",
    "spendguard.platform.offline_python_build",
    "spendguard.platform.release",
    "spendguard.platform.setup",
    "spendguard.store.configuration.config_schema",
})
# Registered by installing the gate, which the read-only command-line path must not do.
ACCESSORS_WIRED_BY_GATE_INSTALLATION = frozenset({
    "spendguard.manage.admission.admission_accessors:_admission_resolvers:arm_billed_ceiling_transports",
})
START_UP_LOADED_MODULES_REPORT = """
import json, sys
loaded = {module.__name__: module.__file__ for module in list(sys.modules.values())
          if (getattr(module, "__name__", None) or "").split(".")[0] == "spendguard" and module.__file__}
gate = sys.modules.get("spendguard.manage.admission.gate")
print(json.dumps({"modules": sorted(loaded), "files": len(set(loaded.values())),
                  "gate_armed": bool(gate and gate._enforcement_armed())}))
"""
DEFERRED_PLATFORM_HOMES_REPORT = """
import importlib, json
import spendguard
from spendguard.platform import platform_accessors
wired_at_start_up = set(platform_accessors._platform_resolvers)
registered = {}
for home in sorted(set(platform_accessors._platform_resolver_providers.values())):
    before = set(platform_accessors._platform_resolvers)
    importlib.import_module(home)
    for symbol in set(platform_accessors._platform_resolvers) - before:
        registered[symbol] = home
names = sorted(spendguard._START_UP_DEFERRED_MODULES)
stable = [name for name in names if getattr(spendguard, name) is getattr(spendguard, name)
          is importlib.import_module("spendguard." + name)]
print(json.dumps({"declared": sorted(platform_accessors._platform_resolver_providers),
                  "wired": sorted(platform_accessors._platform_resolvers),
                  "deferred": sorted(set(registered) - wired_at_start_up),
                  "names": names, "stable": stable}))
"""
DECLARED_SETTING_REPORT = """
import json, sys
import spendguard
from spendguard.store.configuration import config_store
schema = "spendguard.store.configuration.config_schema"
before = schema in sys.modules
value = config_store.declared_setting_value("advisor", "default_model")
from spendguard.store.configuration import config_schema
declared = [entry["default"] for entry in config_schema.SETTINGS
            if (entry["section"], entry["key"]) == ("advisor", "default_model")]
print(json.dumps({"schema_loaded_at_start_up": before, "value": value, "declared": declared}))
"""
WIRED_ACCESSORS_REPORT = """
import json, sys

def import_package_as_launcher(name):
    import spendguard
    return spendguard

package = import_package_as_launcher(LAUNCHER)
gate_before_wiring = "spendguard.manage.admission.gate" in sys.modules
package._wire_every_domain_accessor_resolver()
from spendguard.manage.admission import gate
wired = sorted(f"{name}:{table}:{symbol}" for name, module in list(sys.modules.items())
               if name.startswith("spendguard.") and name.endswith("_accessors")
               for table, value in list(vars(module).items()) if table.endswith("_resolvers") and isinstance(value, dict)
               for symbol in value if isinstance(symbol, str))
print(json.dumps({"gate_before_wiring": gate_before_wiring, "gate_armed": bool(gate._enforcement_armed()),
                  "wired": wired}))
"""


def run_start_up_probe(source, *, with_gate_hook=False, without_site=False):
    """Run one probe in a fresh interpreter whose sitecustomize is the shipped gate hook, or empty.

    ``without_site`` also skips the environment's own .pth files, which import the package first in a hooked venv.
    """
    with tempfile.TemporaryDirectory(prefix="sg-start-up-probe-") as directory:
        Path(directory, "sitecustomize.py").write_text(_sitecustomize_hook_source() if with_gate_hook else "")
        environment = dict(os.environ)
        for name in ("GATE_DISABLE", "SPENDGUARD_NO_AUTOINSTALL"):
            environment.pop(name, None)
        environment["SPENDGUARD_HOME"] = os.fspath(Path(directory, "home"))
        environment["PYTHONPATH"] = os.pathsep.join(
            [directory, *filter(None, [environment.get("PYTHONPATH")]), *(filter(None, sys.path) if without_site else ())])
        completed = subprocess.run([sys.executable, *(["-S"] if without_site else []), "-W", "ignore", "-c", source], env=environment,
                                   capture_output=True, text=True, timeout=START_UP_PROBE_DEADLINE_S)
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.splitlines()[-1])


def test_start_up_source_file_counts_only_go_down_with_the_gate_armed():
    reports = {
        "package_import": run_start_up_probe("import spendguard\n" + START_UP_LOADED_MODULES_REPORT),
        "gate_hook": run_start_up_probe(START_UP_LOADED_MODULES_REPORT, with_gate_hook=True),
    }
    for entry_point, ceiling in START_UP_SOURCE_FILE_CEILINGS.items():
        report = reports[entry_point]
        assert report["gate_armed"], f"{entry_point}: the gate is not armed at start-up"
        assert report["files"] <= ceiling, f"{entry_point}: {report['files']} package files loaded, ceiling {ceiling}"
        loaded = START_UP_FORBIDDEN_MODULES.intersection(report["modules"])
        assert not loaded, f"{entry_point}: start-up loads deferred modules {sorted(loaded)}"


def test_deferred_platform_homes_are_declared_and_deprecated_names_still_resolve():
    report = run_start_up_probe(DEFERRED_PLATFORM_HOMES_REPORT)
    assert report["deferred"], "no platform symbol is deferred, so this test proves nothing"
    undeclared = set(report["deferred"]) - set(report["declared"])
    assert not undeclared, f"deferred platform symbols without a declared home: {sorted(undeclared)}"
    unregistered = set(report["declared"]) - set(report["wired"])
    assert not unregistered, f"declared homes never register: {sorted(unregistered)}"
    assert report["stable"] == report["names"]


def test_declared_setting_reads_load_the_deferred_schema_on_first_use():
    report = run_start_up_probe(DECLARED_SETTING_REPORT)
    assert not report["schema_loaded_at_start_up"]
    assert [report["value"]] == report["declared"]


def test_lazy_command_line_path_wires_every_accessor_the_package_import_wires():
    eager = run_start_up_probe(WIRED_ACCESSORS_REPORT.replace("LAUNCHER", repr("a caller")), without_site=True)
    lazy = run_start_up_probe(WIRED_ACCESSORS_REPORT.replace("LAUNCHER", repr("spendguard.__main__")),
                              without_site=True)
    assert eager["gate_before_wiring"] and not lazy["gate_before_wiring"], "the probe did not reach both paths"
    assert not lazy["gate_armed"], "wiring the read-only command path installed the gate"
    missing = set(eager["wired"]) - set(lazy["wired"]) - ACCESSORS_WIRED_BY_GATE_INSTALLATION
    assert eager["wired"] and not missing, f"accessors unwired on the command-line path: {sorted(missing)}"


if __name__ == "__main__":
    test_start_up_source_file_counts_only_go_down_with_the_gate_armed()
    test_deferred_platform_homes_are_declared_and_deprecated_names_still_resolve()
    test_declared_setting_reads_load_the_deferred_schema_on_first_use()
    test_lazy_command_line_path_wires_every_accessor_the_package_import_wires()
    print("start-up module count: within ceilings, deferred homes declared")
