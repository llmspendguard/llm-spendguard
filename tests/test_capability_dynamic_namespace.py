"""Dynamic module namespaces cannot supply statically proven bindings."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-dynamic-namespace-")
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from spendguard.interface import capability_binding_resolution as resolution
from spendguard.interface.capability_core_classification import capability_adapter_callee, capability_classify_core_bindings

MUTATIONS = (
    "globals()['core'] = other",
    "vars()['core'] = other",
    "import sys\nsetattr(sys.modules[__name__], 'core', other)",
    "import sys as system\nmodule = system.modules[__name__]\nsetattr(module, 'core', other)",
    "import sys\nsys.modules[__name__].core = other",
    "globals().update(core=other)",
    "exec(\"core = other\")",
    "eval(\"(core := other)\")",
    "def mutate():\n    globals()['core'] = other",
)

with TemporaryDirectory(prefix="spendguard-agent-dynamic-namespace-") as directory:
    root = Path(directory)
    original_root = resolution.CAPABILITY_SOURCE_ROOT
    resolution.CAPABILITY_SOURCE_ROOT = root
    try:
        for index, mutation in enumerate(MUTATIONS):
            module = f"dynamic_fixture_{index}"
            (root / f"{module}.py").write_text(
                f"def core(): pass\ndef other(): pass\nalias = core\n{mutation}\n", encoding="utf-8")
            for name in ("core", "alias"):
                reference = f"{module}:{name}"
                _, _, result, reason = resolution.capability_binding_record(
                    SimpleNamespace(reference=reference))
                assert result is None and "dynamic_namespace" in reason, (mutation, name, reason)
                kind, reason = resolution.capability_surface_reference_kind(reference, reference, capability_adapter_callee)
                assert kind == 'unreviewed' and 'dynamic_namespace' in reason, (mutation, name, kind, reason)
            bindings = [SimpleNamespace(reference=f'{module}:{name}') for name in ('core', 'alias')]
            classification, core, _ = capability_classify_core_bindings(bindings)
            assert classification == 'UNREVIEWED_NONE' and core is None, mutation
        (root / "reexport_fixture.py").write_text(
            "from dynamic_fixture_0 import alias\n", encoding="utf-8")
        _, _, result, reason = resolution.capability_binding_record(
            SimpleNamespace(reference="reexport_fixture:alias"))
        assert result is None and "dynamic_namespace" in reason, reason
    finally:
        resolution.CAPABILITY_SOURCE_ROOT = original_root
print("PASS: dynamic namespace bindings remain unreviewed")

with TemporaryDirectory(prefix="spendguard-agent-global-binding-") as directory:
    root = Path(directory)
    original_root = resolution.CAPABILITY_SOURCE_ROOT
    resolution.CAPABILITY_SOURCE_ROOT = root
    try:
        cases = {
            'global_write': "def core(): pass\ndef other(): pass\nalias = core\ndef mutate():\n    global core\n    core = other\nmutate()\n",
            'global_delete': "def core(): pass\nalias = core\ndef mutate():\n    global core\n    del core\n",
            'global_import': "def core(): pass\nalias = core\ndef mutate():\n    global core\n    from elsewhere import other as core\n",
            'global_definition': "def core(): pass\nalias = core\ndef mutate():\n    global core\n    def core(): pass\n",
            'global_augmented': "def core(): pass\nalias = core\ndef mutate():\n    global core\n    core += other\n",
        }
        for module, source in cases.items():
            (root / f'{module}.py').write_text(source, encoding='utf-8')
            for name in ('core', 'alias'):
                _, _, result, reason = resolution.capability_binding_record(SimpleNamespace(reference=f'{module}:{name}'))
                assert result is None and 'dynamic_namespace' in reason, (module, name, reason)
        for module, source in {
            'global_read': "def core(): pass\nalias = core\ndef read():\n    global core\n    return core\n",
        }.items():
            (root / f'{module}.py').write_text(source, encoding='utf-8')
            for name in ('core', 'alias'):
                _, _, result, reason = resolution.capability_binding_record(SimpleNamespace(reference=f'{module}:{name}'))
                assert result is not None and reason is None, (module, name, reason)
        for module, source in {
            'module_rebind': "def core(): pass\ndef other(): pass\nalias = core\ncore = other\n",
            'module_redefinition': "def core(): pass\nalias = core\ndef core(): pass\n",
            'same_rebind': "def core(): pass\nalias = core\ncore = alias\n",
        }.items():
            (root / f'{module}.py').write_text(source, encoding='utf-8')
            _, _, result, reason = resolution.capability_binding_record(SimpleNamespace(reference=f'{module}:core'))
            assert result is None and 'multiple bindings' in reason, (module, reason)
            _, _, result, reason = resolution.capability_binding_record(SimpleNamespace(reference=f'{module}:alias'))
            assert result is not None and reason is None, (module, reason)
    finally:
        resolution.CAPABILITY_SOURCE_ROOT = original_root
print('PASS: global writes and module rebindings are classified conservatively')
