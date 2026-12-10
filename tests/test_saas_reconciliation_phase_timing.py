"""Reconciliation timing records attempted phases, including failed attempts."""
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
