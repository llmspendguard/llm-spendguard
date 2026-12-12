"""Every registered callable must resolve before a surface invokes it."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-binding-resolution-")

import os
import subprocess
import sys
import tempfile

_BINDING_CHILD_ARGUMENT = "--capability-binding-owned-child"
if _BINDING_CHILD_ARGUMENT not in sys.argv:
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-binding-home-") as owned_home:
        environment = dict(os.environ, SPENDGUARD_HOME=owned_home)
        result = subprocess.run([sys.executable, __file__, _BINDING_CHILD_ARGUMENT], env=environment, check=False)
    raise SystemExit(result.returncode)

import spendguard  # noqa: F401  # initialize the public API before importing an interface submodule
from spendguard.interface.capability_registry import CAPABILITIES, resolve_capability_callable


def verify_registered_capability_binding_resolution():
    failures = []
    for capability in CAPABILITIES:
        for variant in capability.variants:
            try:
                resolve_capability_callable(variant.reference)
            except Exception as error:
                failures.append(f"{capability.id}: {variant.reference}: {type(error).__name__}: {error}")
    assert not failures, "\n".join(failures)


if __name__ == "__main__":
    verify_registered_capability_binding_resolution()
    print("Capability binding resolution: pass")
