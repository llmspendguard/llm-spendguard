"""Reconciliation timing records attempted phases, including failed attempts."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-saas-reconciliation-phase-timing-")
import ast
import inspect
from unittest.mock import patch

from spendguard.egress import saas


def check_saas_reconciliation_phase_timing():
    measured = {}
    phase = saas.SAAS_SYNC_RECONCILIATION_PHASES[0]
    with patch.object(saas.time, "monotonic", side_effect=(3.0, 5.0)):
        assert saas.measure_saas_reconciliation_phase(measured, phase, lambda: "ok") == "ok"
    assert measured == {phase: 2.0}
    failed_phase = saas.SAAS_SYNC_RECONCILIATION_PHASES[1]
    def fail_saas_timed_operation():
        raise ValueError("phase failed")
    with patch.object(saas.time, "monotonic", side_effect=(6.0, 9.0)):
        try:
            saas.measure_saas_reconciliation_phase(measured, failed_phase, fail_saas_timed_operation)
        except ValueError:
            pass
        else:
            raise AssertionError("failure was swallowed")
    assert measured[failed_phase] == 3.0


check_saas_reconciliation_phase_timing()
with patch.object(saas, "measure_saas_reconciliation_phase", side_effect=lambda durations, phase, operation: operation()):
    try:
        check_saas_reconciliation_phase_timing()
    except AssertionError:
        print("OK mutation: omitting timing fails the timing guard")
    else:
        raise AssertionError("timing guard accepted missing measurement")


def fake_saas_reconciliation_sync(*, if_due, since, phase_durations):
    phase_durations[saas.SAAS_SYNC_RECONCILIATION_PHASES[0]] = 1.0
    return {"skipped": "test"}


with patch.object(saas, "_sync_with_recovery_scope", fake_saas_reconciliation_sync):
    result = saas.sync()
assert result["phase_wall_seconds"] == {saas.SAAS_SYNC_RECONCILIATION_PHASES[0]: 1.0}
print("OK saas reconciliation phase timing")


def check_declared_saas_sync_phase_coverage(source):
    tree = ast.parse(source)
    timed = {node.args[0].attr for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
             and node.func.id == "timed_saas_sync_phase" and node.args
             and isinstance(node.args[0], ast.Attribute)
             and isinstance(node.args[0].value, ast.Name) and node.args[0].value.id == "SAAS_SYNC_PHASE"}
    assert timed == set(saas.SAAS_SYNC_PHASE_NAMES), (timed, saas.SAAS_SYNC_PHASE_NAMES)


sync_source = inspect.getsource(saas._sync_with_recovery_scope)
check_declared_saas_sync_phase_coverage(sync_source)
try:
    check_declared_saas_sync_phase_coverage(sync_source.replace("SAAS_SYNC_PHASE.trust", "SAAS_SYNC_PHASE.readiness"))
except AssertionError:
    print("OK mutation: removing a sync phase timing fails the coverage guard")
else:
    raise AssertionError("coverage guard accepted a missing sync phase")
