#!/usr/bin/env python3
"""Check retirement mappings against newer sourced status and dated catalog prices."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-retired-successor-data-')
import json
from pathlib import Path
from unittest.mock import patch

from spendguard.store.reference_data import model_catalog, pricing

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests' / 'fixtures'
EVIDENCE = FIXTURES / 'retired_successor_evidence_20261211.json'
REVERIFIED_TARGETS = {'gemini-3.8-flash', 'gemini-4-neon'}


def test_retired_successor_and_history():
    evidence = json.loads(EVIDENCE.read_text())
    after = model_catalog.catalog_seed_document()['models']
    approved = json.loads((FIXTURES / 'approved_successor_answers_20270101.json').read_text())['answers']
    dispute_evidence = evidence['target_prices']['gemini-3.8-flash']
    assert dispute_evidence['two_sources_agree'] is False
    assert after['gemini-3.8-flash']['price_error'] is None
    for item in evidence['mapping']:
        model_id = item['stale_id']
        current = after[model_id]
        newer_status = current.get('capabilities', {})
        vendor_target = newer_status.get('vendor_successor_id')
        expected_target = (vendor_target if newer_status.get('shutdown_date') and
                           newer_status['shutdown_date'] <= current['as_of'] and
                           current.get('successor', {}).get('id') == vendor_target
                           else item['current_target_live_id'])
        # Owner-approved January decisions supersede the December retirement fixture, not its historical rates.
        expected_target = approved[model_id].get('successor', {}).get('id', expected_target)
        if current.get('retired_alias_of') == expected_target and not current.get('availability'):
            assert 'successor' not in current, model_id
        else:
            assert current.get('successor', {}).get('id') == expected_target, model_id
        if vendor_target:
            assert newer_status.get('vendor_status_source'), model_id
        if current.get('price'):
            assert current['price'].get('source') and current['price'].get('verified'), model_id
        with patch.object(model_catalog, 'model_record', side_effect=after.get), patch.object(
                model_catalog, 'all_records', return_value=after):
            priced = pricing._catalog_price(model_id)
            if current.get('price'):
                assert priced and priced['in_'] == current['price']['in_'], model_id
        target = after[expected_target]
        assert target['provider'] == current['provider'], model_id
        if expected_target not in REVERIFIED_TARGETS:
            assert not target.get('successor'), model_id
    for target_id, target_evidence in evidence['target_prices'].items():
        target = after[target_id]
        if not target_evidence['in_catalogue'] and target_id not in REVERIFIED_TARGETS:
            expected = target_evidence['expected_new_rate']
            actual = target.get('price')
            if expected is None:
                assert ((actual is None and target.get('price_error')) or
                        (actual and actual.get('source') and actual.get('verified'))), target_id
            else:
                assert {key: actual[key] for key in expected} == expected, target_id
                assert actual.get('source') and actual.get('verified'), target_id
            assert (target.get('context_window') or {}).get('source'), target_id
            assert (target.get('output_ceiling') or {}).get('source'), target_id


if __name__ == '__main__':
    test_retired_successor_and_history()
    print('PASS retired successors and historical prices')
