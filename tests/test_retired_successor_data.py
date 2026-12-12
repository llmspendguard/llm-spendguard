#!/usr/bin/env python3
"""Pin the owner-approved mapping and unchanged historical catalogue pricing."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-retired-successor-data-')
import json
from pathlib import Path
from unittest.mock import patch

from spendguard.store.reference_data import model_catalog, pricing

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests' / 'fixtures'
BASELINE = FIXTURES / 'model_catalog_eddc406e.json'
EVIDENCE = FIXTURES / 'retired_successor_evidence_20261211.json'


def test_retired_successor_and_history():
    before = json.loads(BASELINE.read_text())['models']
    evidence = json.loads(EVIDENCE.read_text())
    after = model_catalog.catalog_seed_document()['models']
    disputed = after['gemini-3.8-flash'].get('price_error') or ''
    assert all(source in disputed for source in ('LiteLLM', 'OpenRouter', '2026-12-11'))
    dispute_evidence = evidence['target_prices']['gemini-3.8-flash']
    assert dispute_evidence['two_sources_agree'] is False
    for source, keys in (('litellm_provider_own', ('in_', 'out')), ('openrouter', ('in', 'out'))):
        assert all(str(dispute_evidence[source][0][key]) in disputed for key in keys)
    assert after['gemini-3.8-flash']['price'] == before['gemini-3.8-flash']['price']
    for item in evidence['mapping']:
        model_id = item['stale_id']
        current = after[model_id]
        if current.get('retired_alias_of') == item['current_target_live_id']:
            assert 'successor' not in current, model_id
        else:
            assert current.get('successor', {}).get('id') == item['current_target_live_id'], model_id
        if item['same_model_live_id']:
            assert current['retired_alias_of'] == item['same_model_live_id'], model_id
        assert current.get('price') == before[model_id].get('price'), model_id
        assert current.get('price_intervals') == before[model_id].get('price_intervals'), model_id
        with patch.object(model_catalog, 'model_record', side_effect=before.get), patch.object(
                model_catalog, 'all_records', return_value=before):
            historical = pricing._catalog_price(model_id)
        with patch.object(model_catalog, 'model_record', side_effect=after.get), patch.object(
                model_catalog, 'all_records', return_value=after):
            assert pricing._catalog_price(model_id) == historical, model_id
        target = after[item['current_target_live_id']]
        assert target['provider'] == current['provider'], model_id
        assert not target.get('successor'), model_id
    for target_id, target_evidence in evidence['target_prices'].items():
        target = after[target_id]
        if not target_evidence['in_catalogue']:
            expected = target_evidence['expected_new_rate']
            actual = target.get('price')
            if expected is None:
                assert actual is None and target.get('price_error'), target_id
            else:
                assert {key: actual[key] for key in expected} == expected, target_id
                assert actual.get('source') and actual.get('verified'), target_id
            assert (target.get('context_window') or {}).get('source'), target_id
            assert (target.get('output_ceiling') or {}).get('source'), target_id


if __name__ == '__main__':
    test_retired_successor_and_history()
    print('PASS retired successors and historical prices')
