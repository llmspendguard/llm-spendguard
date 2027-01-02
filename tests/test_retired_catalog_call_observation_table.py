"""Observe retired-catalog call behavior with offline SDK transport and isolated ledger."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-retired-catalog-call-observation-table-")
import itertools
from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import tempfile
import json
import pathlib
import os
import socket
import subprocess
import sys
import uuid
import warnings
from unittest.mock import patch

import httpx
import openai
import tiktoken

from spendguard import adapters, calls, config, models, pricing, provider_tokens, vendor_call
from spendguard.generate.execution import execution_accessors, price_identity_judge, submit
from spendguard.manage.admission import gate, budget
from spendguard.manage.admission.model_preflight import preflight_models
from spendguard.store.reference_data import catalog, model_catalog

REQUESTED = 'fixture-retired-model'
TARGET = 'fixture-live-model'
SUBSTITUTE = 'fixture-distinct-model'
PROVIDER = 'openai'
REQUEST_RATE = {'in_': 2.0, 'out': 4.0, 'batch_in': 1.0, 'batch_out': 2.0, 'verified': '2025-01-01'}
TARGET_RATE = {'in_': 6.0, 'out': 8.0, 'batch_in': 3.0, 'batch_out': 4.0, 'verified': '2025-01-01'}
TOKEN_COUNT = 100
OUTPUT_CAP = 64
CEILING = 1.0
OBSERVATION_WORKERS = 4
BYTE_VOCABULARY_SIZE = 256
TOKEN_PATTERN = r'(?s).'
AUTHORED_CASE_CEILING = 1000
FIXTURE = pathlib.Path(__file__).parent / 'fixtures' / 'retired_catalog_call_observation_table.jsonl'
LEGACY_UNPRICED_REFUSAL_REASON = 'The unpriced effective model is refused for a single call by default.'
ESTIMATED_BUDGET_REFUSAL_REASON = 'The effective model has no published price; a current same-kind price estimate exceeds the realtime budget.'
ADMITTED_UNPRICED_ROW_GAP_REASON = 'The uncapped unpriced effective model is admitted, but no call row records the requested id.'


def observe_retired_catalog_call(synced, evidence, priced, substitute_priced, spelling=None, retired_id=None, target_stale=False):
    REQUESTED = retired_id or globals()['REQUESTED']
    requested_record = {'id': REQUESTED, 'provider': PROVIDER, 'price': REQUEST_RATE}
    if spelling:
        requested_record['aliases'] = [spelling]
        requested_record['successor'] = {'id': TARGET, 'decided': '2026-12-11', 'basis': 'fixture'}
    target_record = {'id': TARGET, 'provider': PROVIDER}
    if priced:
        target_record['price'] = TARGET_RATE
    if evidence in ('link', 'link+substitute'):
        requested_record['retired_alias_of'] = TARGET
    substitute_record = {'id': SUBSTITUTE, 'provider': PROVIDER}
    if substitute_priced:
        substitute_record['price'] = TARGET_RATE
    records = {**model_catalog.all_records(), REQUESTED: requested_record,
               TARGET: target_record, SUBSTITUTE: substitute_record}
    facts = {REQUESTED: {'served_substitute': (SUBSTITUTE, 1.0, 'fixture:: substitute', True)}} if evidence in ('substitute', 'identity+substitute', 'link+substitute') else {REQUESTED: {'served_substitute': ('', 1.0, 'fixture', True)}}
    if target_stale:
        facts[TARGET] = {'served_substitute': (SUBSTITUTE, 1.0, 'fixture:: substitute', True)}
    wire = []
    checks = []
    original_check = gate._rt_precheck
    original_usd_check = gate._rt_precheck_usd
    def track_check(provider, model, in_tok, est_out):
        try:
            return original_check(provider, model, in_tok, est_out)
        except gate.SpendGateRefused:
            if not checks:
                checks.append([model, None])
            raise
    def track_usd_check(provider, model, estimate):
        checks.append([model, estimate])
        return original_usd_check(provider, model, estimate)
    def respond(request):
        sent = json.loads(request.content)
        wire.append(sent['model'])
        return httpx.Response(200, json={'id': uuid.uuid4().hex, 'object': 'chat.completion', 'created': 0,
            'model': sent['model'], 'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'ok'},
            'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}})
    key = uuid.uuid4().hex
    encoder = tiktoken.Encoding(name='fixture-byte-encoding', pat_str=TOKEN_PATTERN,
                                mergeable_ranks={bytes([i]): i for i in range(BYTE_VOCABULARY_SIZE)},
                                special_tokens={})
    client = openai.OpenAI(api_key=key, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(respond)))
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(gate, '_rt_precheck_usd', side_effect=track_usd_check))
            stack.enter_context(patch.object(socket.socket, 'connect', side_effect=AssertionError('network disabled')))
            stack.enter_context(patch.object(execution_accessors, 'resolve_call', return_value={'error': 'offline fixture'}))
            stack.enter_context(patch.object(tiktoken, 'get_encoding', return_value=encoder))
            stack.enter_context(patch.object(tiktoken, 'encoding_for_model', return_value=encoder))
            stack.enter_context(patch.dict(provider_tokens._enc_cache, {}, clear=True))
            stack.enter_context(patch.object(provider_tokens, '_char_ratio', side_effect=AssertionError('tokenizer fallback')))
            stack.enter_context(patch.object(gate, '_rt_precheck', side_effect=track_check))
            if target_stale:
                original_substitute = vendor_call.served_substitute
                def stale_target_substitute(provider, model, **kwargs):
                    if model == TARGET:
                        return SUBSTITUTE, 'fixture stale target decision'
                    return original_substitute(provider, model, **kwargs)
                stack.enter_context(patch.object(vendor_call, 'served_substitute', side_effect=stale_target_substitute))
            with patch.dict(os.environ, {'SPENDGUARD_CALLS': '1', 'GATE_ALLOW': '0'}), patch.object(model_catalog, '_load_records', return_value=records), \
             patch.object(models, 'facts', side_effect=lambda name: facts.get(name.split(':')[-1], {})), \
             patch.object(catalog, 'live_model_ids', return_value=[TARGET, SUBSTITUTE] if synced else None), \
             patch.object(catalog, 'lane_model_ids', return_value=None), \
             patch.object(vendor_call, 'serves', return_value=False), \
             patch.object(vendor_call, 'list_models', return_value={'models': [{'id': TARGET}]}), \
             patch.object(price_identity_judge, '_same_model_as_ours', return_value=({REQUESTED: TARGET} if evidence in ('identity', 'identity+substitute') else {}, {})), \
             patch.object(config, 'api_key', return_value=key), patch.object(openai, 'OpenAI', return_value=client), \
             patch.object(gate, '_disabled', return_value=False):
                pf = preflight_models([f'{PROVIDER}:{REQUESTED}'])[0]
                history_cost = pricing.realtime_cost(REQUESTED, 1, 1, provider=PROVIDER)
                history_id = calls.insert(PROVIDER, REQUESTED, 'realtime', history_cost, in_tok=1, out_tok=1,
                                          ts='2026-01-01T00:00:00+00:00', intent='catalog-pin')
                history = calls._calls_db().execute('SELECT rate_in FROM calls WHERE id = ?', (history_id,)).fetchone()[0]
                estimate = pricing.estimate(REQUESTED, n=1, avg_in=TOKEN_COUNT, avg_out=TOKEN_COUNT)
                db = calls._calls_db()
                previous = db.execute('SELECT COALESCE(MAX(rowid), 0) FROM calls').fetchone()[0]
                refusal = None
                notice_model_used = None
                try:
                    result = adapters.call(f'{PROVIDER}:{spelling or REQUESTED}', 'offline', max_tokens=OUTPUT_CAP,
                                           metered_only=not target_stale, _route=False, retries=0, intent=f'catalog-pin-{synced}-{evidence}-{priced}-{substitute_priced}')
                    outcome = result.get('error_type')
                    notice_model_used = (result.get('substitution_notice') or {}).get('model_used')
                except gate.SpendGateRefused as exc:
                    outcome = 'SpendGateRefused'
                    refusal = str(exc)
                row = db.execute('SELECT requested_model, served_model, redirect_reason FROM calls WHERE rowid > ? ORDER BY rowid DESC LIMIT 1', (previous,)).fetchone()
                allowed = None
                if outcome == 'SpendGateRefused':
                    previous_allowed = db.execute('SELECT COALESCE(MAX(rowid), 0) FROM calls').fetchone()[0]
                    before_unpriced = budget.unpriced_since('2020-01-01')
                    allowed_notice_model_used = None
                    with patch.dict(os.environ, {'GATE_ALLOW': '1'}), warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter('always')
                        try:
                            allowed_result = adapters.call(f'{PROVIDER}:{REQUESTED}', 'offline', max_tokens=OUTPUT_CAP,
                                                           metered_only=True, _route=False, retries=0, intent=f'catalog-pin-{synced}-{evidence}-{priced}-{substitute_priced}')
                            allowed_error = allowed_result.get('error_type')
                            allowed_notice_model_used = (allowed_result.get('substitution_notice') or {}).get('model_used')
                        except gate.SpendGateRefused as exc:
                            allowed_error = type(exc).__name__
                    allowed_row = db.execute('SELECT requested_model, served_model, redirect_reason, cost FROM calls WHERE rowid > ? ORDER BY rowid DESC LIMIT 1', (previous_allowed,)).fetchone()
                    allowed = {'error': allowed_error, 'row': list(allowed_row) if allowed_row else None,
                               'dispatch': list(wire),
                               'notice_model_used': allowed_notice_model_used,
                               'warnings': [str(w.message) for w in caught if issubclass(w.category, UserWarning)],
                               'unpriced_before': before_unpriced, 'unpriced_after': budget.unpriced_since('2020-01-01')}
                batch_unpriced = None
                with tempfile.TemporaryDirectory(prefix='spendguard-agent-batch-') as batch_dir:
                    batch_file = pathlib.Path(batch_dir) / 'request.jsonl'
                    batch_file.write_text(json.dumps({'url': '/v1/embeddings', 'body': {'model': REQUESTED, 'input': 'offline'}}) + '\n')
                    batch_estimate = submit.estimate_submission_jsonl_cost(str(batch_file), REQUESTED)
                    assert batch_estimate['token_basis'] == 'tiktoken'
                    assert batch_estimate['in_tok'] == len(encoder.encode('offline'))
                    if outcome == 'SpendGateRefused' and checks[0][1] is None:
                        batch_file.write_text(json.dumps({'url': '/v1/embeddings', 'body': {'model': checks[0][0], 'input': 'offline'}}) + '\n')
                        try:
                            with contextlib.redirect_stdout(io.StringIO()):
                                submit.guarded_submit(str(batch_file), checks[0][0], cap_dollars=0, submit=True, force=True)
                        except (pricing.PriceUnknownError, RuntimeError) as exc:
                            batch_unpriced = type(exc).__name__
                return {'condition': [synced, evidence, priced, substitute_priced], 'preflight': [pf['served'], pf['corrected'], pf['priced'], pf['usable']],
                        'guard_estimates': checks[:1], 'dispatch': wire[:1] if outcome != 'SpendGateRefused' else [], 'notice_model_used': notice_model_used, 'allowed_unpriced': allowed, 'row': list(row) if row else None, 'result_error': outcome,
                        'estimate': estimate, 'historical_rate': history, 'batch_direct_effective_id_unpriced': batch_unpriced, 'refusal': refusal,
                        'batch_direct_effective_id_basis': ('effective ID supplied directly; batch routing from requested ID is unavailable' if batch_unpriced else None),
                        'batch_estimate': batch_estimate}
    finally:
        client.close()


def run_isolated_retired_catalog_case(condition):
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-case-') as home:
        env = dict(os.environ, SPENDGUARD_HOME=home, SPENDGUARD_CALLS='1', GATE_RT_BUDGET=str(CEILING))
        result = subprocess.run([sys.executable, __file__, '--case', json.dumps(condition)],
                                env=env, capture_output=True, text=True, check=False)
        assert result.returncode == 0, (condition, result.stderr[-1200:])
        return json.loads(result.stdout.splitlines()[-1])


def run_isolated_authored_spelling_case(condition):
    with tempfile.TemporaryDirectory(prefix='spendguard-authored-case-') as home:
        env = dict(os.environ, SPENDGUARD_HOME=home, SPENDGUARD_CALLS='1', GATE_RT_BUDGET=str(AUTHORED_CASE_CEILING))
        result = subprocess.run([sys.executable, __file__, '--authored-case', json.dumps(condition)],
                                env=env, capture_output=True, text=True, check=True)
        return json.loads(result.stdout.splitlines()[-1])


def regenerate_retired_catalog_observation_fixture(destination):
    rows = [json.loads(line) for line in FIXTURE.read_text().splitlines() if line.strip()]
    def observe_row(row):
        kind = row.get('kind')
        if kind in (None, 'main_alias'):
            observed = run_isolated_retired_catalog_case(row['condition'])
        elif kind == 'main_authored':
            observed = run_isolated_authored_spelling_case(row['condition'])
        else:
            raise ValueError(f'Unknown catalog observation kind: {kind}')
        updated = {**row, 'observed': observed}
        if row.get('reason') in (LEGACY_UNPRICED_REFUSAL_REASON, ADMITTED_UNPRICED_ROW_GAP_REASON, ESTIMATED_BUDGET_REFUSAL_REASON):
            assert observed['result_error'] == 'SpendGateRefused', observed
            assert 'estimated' in observed['refusal'], observed
            updated['reason'] = ESTIMATED_BUDGET_REFUSAL_REASON
        return updated
    with ThreadPoolExecutor(max_workers=OBSERVATION_WORKERS) as executor:
        output = ''.join(json.dumps(row, sort_keys=True) + '\n' for row in executor.map(observe_row, rows))
    pathlib.Path(destination).write_text(output)


def observe_authored_retired_spelling(model_id, spelling, prefixed=True):
    record = model_catalog.model_record(model_id)
    provider = record['provider']
    wire = []
    def respond(request):
        sent = json.loads(request.content)
        wire.append(sent['model'])
        return httpx.Response(200, json={'id': uuid.uuid4().hex, 'object': 'chat.completion', 'created': 0,
            'model': sent['model'], 'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'ok'},
            'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}})
    key = uuid.uuid4().hex
    encoder = tiktoken.Encoding(name='fixture-byte-encoding', pat_str=TOKEN_PATTERN,
                                mergeable_ranks={bytes([i]): i for i in range(BYTE_VOCABULARY_SIZE)},
                                special_tokens={})
    client = openai.OpenAI(api_key=key, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(respond)))
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(socket.socket, 'connect', side_effect=AssertionError('network disabled')))
            stack.enter_context(patch.object(tiktoken, 'get_encoding', return_value=encoder))
            stack.enter_context(patch.object(tiktoken, 'encoding_for_model', return_value=encoder))
            stack.enter_context(patch.object(config, 'api_key', return_value=key))
            stack.enter_context(patch.object(openai, 'OpenAI', return_value=client))
            stack.enter_context(patch.object(catalog, 'live_model_ids', return_value=None))
            stack.enter_context(patch.object(catalog, 'lane_model_ids', return_value=None))
            stack.enter_context(patch.dict(adapters.PROVIDERS, {provider: {**adapters.PROVIDERS['openai'], 'prefixes': adapters.PROVIDERS[provider]['prefixes']}}))
            requested = f'{provider}:{spelling}' if prefixed else spelling
            try:
                result = adapters.call(requested, 'offline', max_tokens=OUTPUT_CAP,
                                       metered_only=True, _route=False, retries=0, intent='catalog-spelling-pin')
            except ValueError as exc:
                return {'dispatch': wire, 'error_type': type(exc).__name__}
            return {'dispatch': wire, 'error_type': result.get('error_type')}
    finally:
        client.close()


def verify_retired_catalog_call_observation_table():
    rows = [json.loads(line) for line in FIXTURE.read_text().splitlines() if line.strip()]
    expected = [row for row in rows if not row.get('kind')]
    aliases = [row for row in rows if row.get('kind') == 'main_alias']
    authored = [row for row in rows if row.get('kind') == 'main_authored']
    baseline = json.loads((FIXTURE.parent / 'model_catalog_eddc406e.json').read_text())['models']
    evidence = json.loads((FIXTURE.parent / 'retired_successor_evidence_20261211.json').read_text())
    spellings = set()
    for item in evidence['mapping']:
        model_id = item['stale_id']
        record = baseline[model_id]
        names = [model_id, *record.get('aliases', [])]
        names.extend(name for lane in record.get('lane_spellings', {}).values() for name in lane)
        spellings.update((model_id, name, prefixed) for name in names for prefixed in (True, False))
    assert {(*row['condition'], True) if len(row['condition']) == 2 else tuple(row['condition']) for row in authored} == spellings
    conditions = set(itertools.product((False, True), ('link', 'identity', 'substitute', 'none', 'identity+substitute', 'link+substitute'), (False, True), (False, True)))
    assert {tuple(cell['condition']) for cell in expected} == conditions
    assert len(expected) == len(conditions)
    successor_conditions = ((True, 'link+substitute', True, True, 'fixture alias'),
                            (True, 'link+substitute', False, True, 'fixture alias'),
                            (True, 'link+substitute', True, True, 'fixture alias', None, True))
    with ThreadPoolExecutor(max_workers=OBSERVATION_WORKERS) as executor:
        actual_rows = executor.map(run_isolated_retired_catalog_case, (cell['condition'] for cell in expected))
        alias_rows = executor.map(run_isolated_retired_catalog_case, (cell['condition'] for cell in aliases))
        authored_rows = executor.map(run_isolated_authored_spelling_case, (cell['condition'] for cell in authored))
        successor_rows = executor.map(run_isolated_retired_catalog_case, successor_conditions)
        for cell, actual in zip(expected, actual_rows):
            assert cell['against_contract'] in ('KEEP', 'CHANGE') and cell['reason']
            dispatch = actual['allowed_unpriced'] or actual
            if dispatch['notice_model_used'] is not None:
                assert dispatch['dispatch'] == [dispatch['notice_model_used']], (cell['condition'], dispatch)
            synced, evidence_kind, _, _ = cell['condition']
            if synced and evidence_kind in ('substitute', 'identity+substitute', 'link+substitute') and dispatch['dispatch']:
                assert dispatch['dispatch'] == [SUBSTITUTE], (cell['condition'], dispatch)
            else:
                assert SUBSTITUTE not in dispatch['dispatch'], (cell['condition'], dispatch)
            assert actual == cell['observed'], (cell['condition'], actual, cell['observed'])
        for cell, actual in zip(aliases, alias_rows):
            dispatch = actual['allowed_unpriced'] or actual
            if dispatch['notice_model_used'] is not None:
                assert dispatch['dispatch'] == [dispatch['notice_model_used']], (cell['condition'], dispatch)
            if cell['condition'][0] and dispatch['dispatch']:
                assert dispatch['dispatch'] == [TARGET], (cell['condition'], dispatch)
            else:
                assert SUBSTITUTE not in dispatch['dispatch'], (cell['condition'], dispatch)
            assert actual == cell['observed'], (cell['condition'], actual, cell['observed'])

        for cell, actual in zip(authored, authored_rows):
            assert actual == cell['observed'], (cell['condition'], actual, cell['observed'])

        # A catalog successor must win over a distinct, served cached substitute.
        for condition, actual in zip(successor_conditions, successor_rows):
            dispatched = actual['allowed_unpriced'] or actual
            if dispatched['dispatch']:
                assert dispatched['dispatch'] == [TARGET], (condition, dispatched)
                assert dispatched['notice_model_used'] == TARGET, (condition, dispatched)
            else:
                assert actual['result_error'] == 'SpendGateRefused', (condition, actual)
                assert actual['guard_estimates'][0][0] == TARGET, (condition, actual)
                assert actual['guard_estimates'][0][1] > CEILING, (condition, actual)
                assert 'estimated' in actual['refusal'], (condition, actual)


if __name__ == '__main__':
    gate.install(register_interpreter=False)
    if '--authored-case' in sys.argv:
        print(json.dumps(observe_authored_retired_spelling(*json.loads(sys.argv[2])), sort_keys=True))
    elif '--case' in sys.argv:
        print(json.dumps(observe_retired_catalog_call(*json.loads(sys.argv[2])), sort_keys=True))
    elif '--observe' in sys.argv:
        if '--fixture-output' in sys.argv:
            regenerate_retired_catalog_observation_fixture(sys.argv[sys.argv.index('--fixture-output') + 1])
        else:
            cases = itertools.product((False, True), ('link', 'identity', 'substitute', 'none', 'identity+substitute', 'link+substitute'), (False, True), (False, True))
            aliases = (row['condition'] for row in (json.loads(line) for line in FIXTURE.read_text().splitlines())
                       if row.get('kind') == 'main_alias')
            with ThreadPoolExecutor(max_workers=OBSERVATION_WORKERS) as executor:
                for observed in executor.map(run_isolated_retired_catalog_case, itertools.chain(cases, aliases)):
                    print(json.dumps(observed, sort_keys=True), flush=True)
    else:
        verify_retired_catalog_call_observation_table()
        print('retired catalog observation table passed')
