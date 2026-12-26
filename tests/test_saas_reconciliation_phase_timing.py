"""Reconciliation timing records attempted phases, including failed attempts."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-saas-reconciliation-phase-timing-")
import ast
import inspect
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard.egress import saas


def check_saas_reconciliation_phase_timing():
    measured = {}
    phase = saas.SAAS_SYNC_RECONCILIATION_PHASES[0]
    with patch.object(saas, "time", private_module_time(saas, monotonic=Mock(side_effect=(3.0, 5.0)))):
        assert saas.measure_saas_reconciliation_phase(measured, phase, lambda: "ok") == "ok"
    assert measured == {phase: 2.0}
    failed_phase = saas.SAAS_SYNC_RECONCILIATION_PHASES[1]
    def fail_saas_timed_operation():
        raise ValueError("phase failed")
    with patch.object(saas, "time", private_module_time(saas, monotonic=Mock(side_effect=(6.0, 9.0)))):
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


def test_saas_sync_chat_check_is_in_phase():
    active = []
    observed = []
    order = []
    complete = {"complete": True, "coverage": 100, "provider_total": 0, "ungoverned": 0,
                "standing_gap": {}, "period": {}}
    def observe_sync_phase(durations, phase, operation, **kwargs):
        order.append(phase)
        if phase in (saas.SAAS_SYNC_PHASE.readiness, saas.SAAS_SYNC_PHASE.contributor, saas.SAAS_SYNC_PHASE.due):
            return True, ""
        if phase == saas.SAAS_SYNC_PHASE.batch_reconciliation:
            return complete
        if phase == saas.SAAS_SYNC_PHASE.chat:
            active.append(phase)
            try:
                return operation(**kwargs)
            finally:
                active.pop()
        return {}
    def observe_chat_check(chat, run_chat):
        observed.append(tuple(active))
        return {"skipped": "disabled"}
    with (patch.object(saas, "measure_saas_reconciliation_phase", side_effect=observe_sync_phase),
          patch.object(saas, "_saas_sync_chat_result", side_effect=observe_chat_check)):
        saas._sync_with_recovery_scope(if_due=True)
    assert observed == [(saas.SAAS_SYNC_PHASE.chat,)], observed
    assert tuple(order) == saas.SAAS_SYNC_PHASE_NAMES, order


test_saas_sync_chat_check_is_in_phase()
