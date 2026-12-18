"""Hook-less regression: concurrent first-touch of a lazily wired accessor resolver must never see "not wired".

Production failure (2026-12-07): honestreview ran two reviewers in one process; both first-touched
`routing_accessors.resolve__lane_fee` together. The first thread emptied the pending-loader list and began importing
`lane_balance`; the second found its resolver unset and the list already empty, and raised
"routing_accessors._lane_fee resolver not wired". No startup hook had imported the home earlier, so nothing hid the
window. Every lazy accessor leaf shares that pending-loader protocol, so each is exercised here.

Each case runs in a fresh hook-less child: a shadow `sitecustomize` proves spendguard was not preloaded, user site is
off, the gate is disabled, and SPENDGUARD_HOME is a throwaway directory. Nothing contacts a provider.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lazy-accessor-concurrent-first-touch-hookless-")
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import spendguard

CONCURRENT_FIRST_TOUCH_THREADS = 8
SYNTHETIC_HOME_ENTRY_WAIT_S = 30
CHILD_PROCESS_TIMEOUT_S = 300
LAZY_LOADER_REGISTRAR_PREFIX = "register_"
LAZY_LOADER_REGISTRAR_SUFFIX = "lazy_loader"
ACCESSOR_LEAF_FILE_SUFFIX = "_accessors.py"
PROBE_LANE_NAME = "concurrent-first-touch-probe-lane"
PROBE_TOTAL_FEE = 0.0
NOT_WIRED_MESSAGE_FRAGMENT = "resolver not wired"

ROUTING_LANE_FEE_CHILD_SOURCE = r'''
import json, sys, threading
thread_count, probe_lane, probe_total_fee = int(sys.argv[1]), sys.argv[2], float(sys.argv[3])
import spendguard  # the normal import path: registers the routing lazy loader, does not import lane_balance
from spendguard.manage.routing import routing_accessors
home_preloaded = "spendguard.manage.routing.lane_balance" in sys.modules
start_together = threading.Barrier(thread_count)
outcomes = []
def first_touch_lane_fee():
    start_together.wait()
    try:
        routing_accessors.resolve__lane_fee(probe_lane, thread_count, probe_total_fee)
        outcomes.append("returned")
    except Exception as exc:
        outcomes.append(f"{type(exc).__name__}: {exc}")
threads = [threading.Thread(target=first_touch_lane_fee) for _ in range(thread_count)]
[t.start() for t in threads]
[t.join() for t in threads]
print(json.dumps({"home_preloaded": home_preloaded, "outcomes": outcomes}))
'''

SYNTHETIC_HOME_SOURCE = r'''
import sys
gate = sys.modules["concurrent_first_touch_probe_gate"]
gate.all_threads_entered.wait(gate.entry_wait_s)
getattr(gate.accessors, "set_" + gate.probe_symbol + "_resolver")(gate.probe_resolver)
'''

PROTOCOL_CHILD_SOURCE = r'''
import importlib, json, sys, threading, types
accessor_module_name, registrar_name, thread_count, entry_wait_s, home_dir = (
    sys.argv[1], sys.argv[2], int(sys.argv[3]), float(sys.argv[4]), sys.argv[5])
import spendguard  # the normal import path: registers every leaf's real lazy loaders
accessors = importlib.import_module(accessor_module_name)
probe_token = "concurrent-first-touch-probe-resolved"
gate = types.ModuleType("concurrent_first_touch_probe_gate")
gate.accessors, gate.entry_wait_s = accessors, entry_wait_s
gate.probe_symbol = "concurrent_first_touch_probe"
gate.probe_resolver = lambda: probe_token
gate.all_threads_entered = threading.Event()
sys.modules[gate.__name__] = gate
sys.path.insert(0, home_dir)
getattr(accessors, registrar_name)(lambda: importlib.import_module("concurrent_first_touch_probe_home"))
entered_lock, entered = threading.Lock(), [0]
start_together = threading.Barrier(thread_count)
outcomes = []
def first_touch_probe_resolver():
    start_together.wait()
    with entered_lock:
        entered[0] += 1
        if entered[0] == thread_count:
            gate.all_threads_entered.set()   # the home finishes importing only once every thread is inside resolve
    try:
        resolved = getattr(accessors, "resolve_" + gate.probe_symbol)()
        outcomes.append("returned" if resolved == probe_token else f"wrong value: {resolved!r}")
    except Exception as exc:
        outcomes.append(f"{type(exc).__name__}: {exc}")
threads = [threading.Thread(target=first_touch_probe_resolver) for _ in range(thread_count)]
[t.start() for t in threads]
[t.join() for t in threads]
print(json.dumps({"outcomes": outcomes}))
'''

FAILING_LOADER_CHILD_SOURCE = r'''
import importlib, json, sys
accessor_module_name, registrar_name = sys.argv[1], sys.argv[2]
import spendguard
accessors = importlib.import_module(accessor_module_name)
probe_symbol, probe_token = "failing_loader_probe", "failing-loader-probe-resolved"
class FailingLoaderProbeError(Exception):
    pass
loader_attempts = []
def fail_once_then_register():
    loader_attempts.append(len(loader_attempts))
    if len(loader_attempts) == 1:
        raise FailingLoaderProbeError("first home import failed")
    getattr(accessors, "set_" + probe_symbol + "_resolver")(lambda: probe_token)
getattr(accessors, registrar_name)(fail_once_then_register)
resolve_probe = getattr(accessors, "resolve_" + probe_symbol)
outcomes = []
for _ in range(2):
    try:
        outcomes.append("returned" if resolve_probe() == probe_token else "wrong value")
    except Exception as exc:
        outcomes.append(f"{type(exc).__name__}: {exc}")
print(json.dumps({"outcomes": outcomes}))
'''
FAILING_LOADER_EXPECTED_OUTCOMES = ["FailingLoaderProbeError: first home import failed", "returned"]


def run_hookless_child(child_source, child_arguments, scratch_root):
    """Run `child_source` in a fresh interpreter with no startup hook and an isolated spendguard home."""
    startup_dir = scratch_root / "hookless-startup"
    startup_dir.mkdir(exist_ok=True)
    startup_marker = startup_dir / "startup-marker"
    startup_marker.unlink(missing_ok=True)
    (startup_dir / "sitecustomize.py").write_text(
        "import os, pathlib, sys\n"
        "assert 'spendguard' not in sys.modules\n"
        "pathlib.Path(os.environ['SG_HOOKLESS_STARTUP_MARKER']).touch()\n"
    )
    spendguard_home = scratch_root / "spendguard-home"
    spendguard_home.mkdir(exist_ok=True)
    child_script = scratch_root / "concurrent_first_touch_child.py"
    parent_package_location = Path(spendguard.__file__).resolve()
    child_script.write_text(child_source + '\nprint(json.dumps({"package_location": spendguard.__file__}))\n')
    environment = dict(os.environ, PYTHONPATH=os.pathsep.join((str(startup_dir), str(parent_package_location.parent.parent))),
                       PYTHONNOUSERSITE="1", GATE_DISABLE="1",
                       SPENDGUARD_HOME=str(spendguard_home), SG_HOOKLESS_STARTUP_MARKER=str(startup_marker))
    completed = subprocess.run([sys.executable, str(child_script), *map(str, child_arguments)], capture_output=True,
                               text=True, check=False, env=environment, timeout=CHILD_PROCESS_TIMEOUT_S)
    assert startup_marker.exists(), "hook-less startup module did not run in the child"
    assert completed.returncode == 0, (completed.returncode, completed.stdout, completed.stderr)
    child_output_lines = completed.stdout.strip().splitlines()
    child_package_location = Path(json.loads(child_output_lines[-1])["package_location"]).resolve()
    assert child_package_location == parent_package_location, (
        f"child imported a different source tree: child {child_package_location}; parent {parent_package_location}"
    )
    return json.loads(child_output_lines[-2])


def assert_every_first_touch_resolved(case_label, outcomes):
    not_wired = [outcome for outcome in outcomes if NOT_WIRED_MESSAGE_FRAGMENT in outcome]
    assert len(outcomes) == CONCURRENT_FIRST_TOUCH_THREADS, (case_label, outcomes)
    assert not not_wired, f"{case_label}: {len(not_wired)}/{len(outcomes)} concurrent first-touches saw {not_wired[0]!r}"
    assert outcomes == ["returned"] * CONCURRENT_FIRST_TOUCH_THREADS, (case_label, outcomes)


def lazy_accessor_leaves():
    """Every accessor leaf of the installed package that exposes a lazy-loader registrar, by module name."""
    package_root = Path(importlib.util.find_spec("spendguard").origin).parent
    leaves = []
    for leaf_path in sorted(package_root.rglob(f"*{ACCESSOR_LEAF_FILE_SUFFIX}")):
        module_name = ".".join(("spendguard", *leaf_path.relative_to(package_root).with_suffix("").parts))
        registrars = [line.split("(")[0][len("def "):] for line in leaf_path.read_text().splitlines()
                      if line.startswith(f"def {LAZY_LOADER_REGISTRAR_PREFIX}")
                      and line.split("(")[0].endswith(LAZY_LOADER_REGISTRAR_SUFFIX)]
        leaves.extend((module_name, registrar) for registrar in registrars)
    return leaves


with tempfile.TemporaryDirectory(prefix="sg-concurrent-first-touch-") as scratch_name:
    scratch_root = Path(scratch_name)

    # 1. The production symptom, exactly: the real routing home, the real `_lane_fee` forwarder.
    routing_result = run_hookless_child(ROUTING_LANE_FEE_CHILD_SOURCE,
                                        (CONCURRENT_FIRST_TOUCH_THREADS, PROBE_LANE_NAME, PROBE_TOTAL_FEE), scratch_root)
    assert routing_result["home_preloaded"] is False, "lane_balance was imported before first touch; the window is hidden"
    assert_every_first_touch_resolved("routing_accessors._lane_fee", routing_result["outcomes"])
    print(f"PASS hook-less: {CONCURRENT_FIRST_TOUCH_THREADS} concurrent first-touches of routing _lane_fee all resolved")

    # 2. The shared protocol, on every lazy leaf: a home whose import cannot finish until every thread is inside
    #    resolve holds the window open deterministically, so a leaf that drops a loader before it returns fails here.
    (scratch_root / "concurrent_first_touch_probe_home.py").write_text(SYNTHETIC_HOME_SOURCE)
    leaves = lazy_accessor_leaves()
    assert leaves, "no lazy accessor leaf found; the discovery no longer matches the registrar naming protocol"
    for accessor_module_name, registrar_name in leaves:
        protocol_result = run_hookless_child(
            PROTOCOL_CHILD_SOURCE,
            (accessor_module_name, registrar_name, CONCURRENT_FIRST_TOUCH_THREADS, SYNTHETIC_HOME_ENTRY_WAIT_S,
             scratch_root),
            scratch_root)
        assert_every_first_touch_resolved(accessor_module_name, protocol_result["outcomes"])
        # 3. A loader that raised must stay pending: the caller sees the real error, and the next access retries it
        #    rather than reporting the resolver as unwired for the rest of the process.
        failing_loader_result = run_hookless_child(FAILING_LOADER_CHILD_SOURCE, (accessor_module_name, registrar_name),
                                                   scratch_root)
        assert failing_loader_result["outcomes"] == FAILING_LOADER_EXPECTED_OUTCOMES, (
            accessor_module_name, failing_loader_result["outcomes"])
    print(f"PASS hook-less: concurrent first-touch resolved, and a failed loader stayed pending, "
          f"on all {len(leaves)} lazy accessor leaves: "
          + ", ".join(name.rsplit(".", 1)[-1] for name, _ in leaves))
