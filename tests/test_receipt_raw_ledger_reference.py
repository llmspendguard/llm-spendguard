"""Raw ledger reference agrees with the frozen receipt implementation."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)

import importlib.util
import os
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from spendguard import budget

FIRST_ESTIMATE_FIXTURE_COST = '12.50'
SECOND_ESTIMATE_FIXTURE_COST = '7.25'
FIRST_API_FIXTURE_COST = '3.00'
SECOND_API_FIXTURE_COST = '4.25'
FIXTURE_PLAN_USD = '100'


def test_raw_ledger_reference_matches_frozen_legacy():
    root = Path(__file__).resolve().parents[1]
    script = root / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_reference_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    frozen_path = root / 'tests/fixtures/receipt_main_288cf97c_tally.py'
    spec = importlib.util.spec_from_file_location(
        'spendguard.analyze.spend_reporting.receipt_main_raw_reference', frozen_path)
    frozen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(frozen)
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup
    from spendguard.analyze.spend_reporting.receipt_snapshot_materializer import refresh_receipt_render_snapshot
    today, _, _ = frozen._windows()
    first_project, second_project = uuid4().hex, uuid4().hex
    events = (
        {'project': first_project, 'cost': FIRST_ESTIMATE_FIXTURE_COST, 'kind': 'est_chat', 'basis': 'subscription'},
        {'project': second_project, 'cost': SECOND_ESTIMATE_FIXTURE_COST, 'kind': 'est_chat', 'basis': 'subscription'},
        {'project': first_project, 'cost': FIRST_API_FIXTURE_COST, 'kind': 'api', 'basis': 'metered'},
        {'project': second_project, 'cost': SECOND_API_FIXTURE_COST, 'kind': 'api', 'basis': 'metered'},
    )
    for event in events:
        budget._record_spend_event(provider='fixture', model=None, source='fixture',
                                   dedup_key=uuid4().hex,
                                   occurred_at=today + 'T12:00:00+00:00', **event)
    projects = {event['project'] for event in events}
    complete_receipt_fixture_rollup()
    with patch.dict(os.environ, {'SPENDGUARD_PLAN_USD': FIXTURE_PLAN_USD}):
        expected = {project: frozen.tally(project=project) for project in projects}
        actual = probe.receipt_raw_ledger_reference_tallies(projects)
        snapshot = refresh_receipt_render_snapshot()
        assert probe.compare_receipt_rendered_text(snapshot, expected, actual) == []
    assert actual == expected, (actual, expected)


def test_raw_ledger_reference_covers_reconciliation_and_source_families():
    root = Path(__file__).resolve().parents[1]
    script = root / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_reference_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    from spendguard.analyze.spend_reporting import receipt_tally
    from spendguard.store.money_ledger import require_ready_receipt_rollups
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup
    today, _, _ = receipt_tally._windows()
    project = uuid4().hex
    families = {'codex': 'codex', 'claude-code': 'claude-code', 'claude-ai': 'claude-ai',
                'gemini': 'gemini', 'grok': 'grok', 'kimi-code': 'kimi-code',
                'zai-coding': 'zai-coding', 'fixture': 'other'}
    for source in families:
        budget._record_spend_event(provider='fixture', model=None, source=source, dedup_key=uuid4().hex,
                                   occurred_at=today + 'T12:00:00+00:00', project=project,
                                   cost=FIRST_ESTIMATE_FIXTURE_COST, kind='est_chat', basis='subscription')
    budget.record_reconciled(today, 'fixture', float(FIRST_API_FIXTURE_COST), project=project)
    complete_receipt_fixture_rollup()
    with patch.dict(os.environ, {'SPENDGUARD_PLAN_USD': FIXTURE_PLAN_USD}):
        expected = receipt_tally.tally(project=project)
        probe.receipt_raw_ledger_reference_tallies({project})
        actual = probe.receipt_raw_ledger_reference_tallies({project}, families)[project]
        assert probe.compare_receipt_project_tallies({project: expected}, lambda _: actual) == []
        with require_ready_receipt_rollups():
            grouped = receipt_tally.receipt_grouped_project_tallies({project})
        assert probe.compare_receipt_project_tallies(grouped, lambda _: actual) == []


if __name__ == '__main__':
    test_raw_ledger_reference_matches_frozen_legacy()
    test_raw_ledger_reference_covers_reconciliation_and_source_families()
