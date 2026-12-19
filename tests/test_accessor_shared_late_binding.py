"""The platform-owned late-binding helper preserves resolver dispatch."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-accessor-shared-late-binding-")

import sys


def shared_late_binding_probe(value):
    return ("original", value)


def test_shared_accessor_late_binding():
    from spendguard.platform import bind_accessor_module_function

    original = shared_late_binding_probe
    bound = bind_accessor_module_function(original)
    assert bound("value") == ("original", "value")
    module = sys.modules[__name__]
    try:
        module.shared_late_binding_probe = lambda value: ("patched", value)
        assert bound("value") == ("patched", "value")
        module.shared_late_binding_probe = None
        assert bound("value") == ("original", "value")
    finally:
        module.shared_late_binding_probe = original
    local = lambda value: value  # noqa: E731
    assert bind_accessor_module_function(local) is local
    assert bind_accessor_module_function(None) is None


if __name__ == "__main__":
    test_shared_accessor_late_binding()
