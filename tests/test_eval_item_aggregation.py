"""Offline regression for item-level chunk aggregation and complete JSON rendering."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-eval-item-aggregation-")
import datetime
import json
from decimal import Decimal

from spendguard.manage.admission import sample_judging as sj

ITEM_LIMIT = 2

def check_bar_exemption_guard(allows_exemptions=False):
    sample = [f'sample-entry-{i}' for i in range(ITEM_LIMIT + 1)]
    bar = 'every item must pass'
    plan = sj._plan_sample_judge_requests('judge', bar, sample, fit_item_aggregation, {})
    def judge_exemption_reply(prompt, schema):
        if 'decidable' in schema['properties']:
            return {'decidable': True, 'criterion': 'each item passes', 'aggregation': 'all',
                    'minimum_fraction': None, 'allows_exemptions': allows_exemptions}
        assert ('not applicable per item' in schema['properties']['items']['items']['properties']['result']['enum']) == allows_exemptions
        items = json.loads(prompt.split('\nITEMS:\n', 1)[1])
        return {'items': [{'key': item['key'], 'result': 'not applicable per item' if item['key'] == 0 else 'pass',
                           'finding': 'unjudged'} for item in items]}
    verdict, failure = sj._judge_eval_chunks('judge', bar, plan, fit_item_aggregation,
                                              judge_exemption_reply, lambda value: value)
    if allows_exemptions:
        assert failure is None and verdict['pass'] and verdict['exempt_count'] == 1
    else:
        assert verdict is None and failure == 'unparseable chunk reply'

def fit_item_aggregation(_judge, prompt, _schema):
    return prompt.count('sample-entry-') <= ITEM_LIMIT


def run_item_aggregation(mode):
    sample = [f'sample-entry-{i}' for i in range(ITEM_LIMIT + 1)]
    plan = sj._plan_sample_judge_requests('judge', 'every applicable item passes', sample,
                                          fit_item_aggregation, {})
    requests = []
    def fake_item_judge(prompt, schema):
        requests.append(prompt)
        if 'items' not in schema['properties']:
            return {'decidable': mode != 'cross', 'criterion': 'each item passes',
                    'aggregation': 'none' if mode == 'no-rule' else 'fraction' if mode == 'fraction' else 'all',
                    'minimum_fraction': 0.5 if mode == 'fraction' else None, 'allows_exemptions': True}
        items = json.loads(prompt.split('\nITEMS:\n', 1)[1])
        return {'items': [{'key': item['key'], 'result': ('not applicable per item' if mode == 'none'
                          else 'fail' if item['key'] == 2 and mode in ('fail', 'fraction') else 'pass'),
                          'finding': 'failed item'} for item in items]}
    result, failure = sj._judge_eval_chunks('judge', 'every applicable item passes', plan, fit_item_aggregation,
                                             fake_item_judge, lambda x: x)
    return result, failure, requests


check_bar_exemption_guard()
check_bar_exemption_guard(True)
result, failure, requests = run_item_aggregation('fail')
assert failure is None and not result['pass'] and result['score'] == 2 / 3
assert len(requests) == 3 and 'failed item' in result['rationale']
result, failure, requests = run_item_aggregation('fraction')
assert failure is None and result['pass'] and result['score'] == 2 / 3
result, failure, requests = run_item_aggregation('no-rule')
assert result is None and failure == 'bar has no derivable aggregation rule' and len(requests) == 1
result, failure, requests = run_item_aggregation('cross')
assert result is None and failure and len(requests) == 1
result, failure, requests = run_item_aggregation('none')
assert result['exempt_count'] == ITEM_LIMIT + 1 and failure == 'no applicable items'
rendered = sj._eval_render_item({'date': datetime.date.min, 'decimal': Decimal('1.25'), 'bytes': b'a'})
assert json.loads(rendered) == {'date': str(datetime.date.min), 'decimal': '1.25', 'bytes': "b'a'"}
mixed_keys = {datetime.date.min: Decimal('2'), 5: (b'b', {6: 'nested'})}
assert json.loads(sj._eval_render_item(mixed_keys)) == {str(datetime.date.min): '2', '5': ["b'b'", {'6': 'nested'}]}
assert len(json.loads(sj._eval_render_item({5: 'number', '5': 'text'}))) == 2
print('PASS item aggregation and JSON rendering')
