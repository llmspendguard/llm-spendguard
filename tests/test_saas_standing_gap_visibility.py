"""Preserve reconciliation gap evidence in SaaS command and sync results."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-saas-standing-gap-visibility-')
from unittest.mock import patch

from spendguard.egress import saas


def check_saas_standing_gap_visibility():
    gap = {"status": "evaluated", "count": 2, "completed_requests": 3, "cost": "UNKNOWN"}
    period = {"since": "2026-06-01", "until": None}
    complete = {"complete": True, "coverage": 100, "provider_total": 4, "ungoverned": 0,
                "standing_gap": gap, "period": period}
    projected = saas._saas_reconciliation_command_result(complete)
    assert projected["complete"] is True and projected["standing_gap"] == gap and projected["period"] == period
    incomplete = saas._saas_reconciliation_command_result({"complete": False, "standing_gap": gap, "period": period})
    assert incomplete["standing_gap"] == gap and "provider_total" not in incomplete
    phases = saas.SAAS_SYNC_PHASE
    def simulate_gap_sync_phase(durations, phase, operation, **kwargs):
        if phase in (phases.readiness, phases.contributor):
            return True, ""
        if phase == phases.batch_reconciliation:
            return complete
        return {}
    with (patch.object(saas, "measure_saas_reconciliation_phase", side_effect=simulate_gap_sync_phase),
          patch.object(saas, "_saas_sync_chat_result", return_value={})):
        result = saas._sync_with_recovery_scope()
    assert result["reconciliation"]["complete"] is True
    assert result["reconciliation"]["standing_gap"] == gap


check_saas_standing_gap_visibility()
print("OK SaaS standing gap visibility")
