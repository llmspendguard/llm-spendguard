"""Offline proof of missing calls-table intent budget semantics."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix='sg-test-intent-budget-read-missing-calls-table-without-marker-reads-zero-')

import sys

import ast
import contextlib
import inspect
import textwrap
import datetime
import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import tempfile
import traceback
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

MISSING_CALLS_SOURCE = pathlib.Path(importlib.util.find_spec('spendguard').origin).resolve()
MISSING_CALLS_MODEL = 'gpt-5-nano'
MISSING_CALLS_ANTHROPIC_MODEL = 'claude-haiku-4-5'
MISSING_CALLS_INTENT = 'missing-calls:proof'
MISSING_CALLS_PROMPT = 'offline proof'
MISSING_CALLS_OUTPUT = 64
MISSING_CALLS_INPUT_USAGE = 100
MISSING_CALLS_OUTPUT_USAGE = 32
MISSING_CALLS_COUNT = 8
MISSING_CALLS_HEADROOM = 2.5
MISSING_CALLS_ADAPTER_CAP_FACTOR = 1_000_000
MISSING_CALLS_RUNNER_TREE = ast.parse((pathlib.Path(__file__).resolve().parent / 'test_runner.py').read_text())
MISSING_CALLS_RUNNER_BUDGET = next(ast.literal_eval(node.value) for node in MISSING_CALLS_RUNNER_TREE.body
                                   if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'FILE_BUDGET_S' for target in node.targets))
from _runner_budget_calibration import effective_runner_budget_scale
MISSING_CALLS_RUNNER_BUDGET *= effective_runner_budget_scale()
MISSING_CALLS_DEADLINE = time.monotonic() + MISSING_CALLS_RUNNER_BUDGET / 2
MISSING_CALLS_KEY = uuid.uuid4().hex
MISSING_CALLS_FILE = 'file-' + uuid.uuid4().hex
MISSING_CALLS_BATCH = 'batch-' + uuid.uuid4().hex
MISSING_CALLS_RESPONSE = 'response-' + uuid.uuid4().hex
MISSING_CALLS_TABLES = {'estimate': 'gate_ledger', 'batch1': 'gate_ledger', 'registered': 'batch_jobs', 'adapter400': 'spend_events', 'unlabelled_realtime': 'gate_calls', 'unlabelled_batch': 'spend_events', 'unlabelled_anthropic_batch': 'gate_calls', 'adoption': 'batch_jobs', 'pending': 'offload_pending', 'reconciled': 'spend_events', 'violation': 'billed_violation_events', 'deadletter': 'spend_events', 'legacy': 'spend_events'}
MISSING_CALLS_STATES = ('estimate', 'batch1', 'registered', 'adapter400', 'unlabelled_realtime', 'unlabelled_batch', 'unlabelled_anthropic_batch', 'adoption', 'pending', 'reconciled', 'violation', 'deadletter', 'marker', 'corrupt', 'cap', 'present', 'legacy')


def missing_calls_chain(exc):
    seen, chain = set(), []
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        frames = traceback.extract_tb(exc.__traceback__)
        chain.append({'type': type(exc).__module__ + '.' + type(exc).__qualname__, 'message': str(exc), 'frame': (frames[-1].name if frames else None)})
        exc = exc.__cause__
    return chain


def missing_calls_child(state, backend, recording, cap):
    import spendguard
    spendguard.require()
    import httpx
    import httpx2
    import openai
    import anthropic
    from spendguard import config, gate, pricing, submit
    from spendguard.generate.execution import adapters, batch_tracker
    from spendguard.manage.admission import budget, bulkgate
    from spendguard.store.call_corpus import calls
    from spendguard.store.spend_search.ledger_read_contracts import LedgerReadError, LedgerQueryDeadline, LedgerReadSchemaError
    print('IDENTITY ' + json.dumps({'source': spendguard.__file__, 'home': str(pathlib.Path(config.db_path()).parent.resolve())}), flush=True)
    if backend == 'sqlite':
        config.save_config(lambda cfg: cfg.setdefault('budget', {}).update(backend='sqlite'), reason='offline proof')
    gate.install(register_interpreter=False)
    unit = pricing.realtime_cost(MISSING_CALLS_MODEL, MISSING_CALLS_INPUT_USAGE, MISSING_CALLS_OUTPUT_USAGE, provider='openai')
    behavior = {'status': 200, 'metadata': {}}
    requests = []
    def transport(request):
        requests.append(str(request.url.path))
        if request.url.path == '/v1/chat/completions':
            if behavior['status'] != 200:
                return httpx.Response(behavior['status'], json={'error': {'message': 'offline rejection', 'type': 'invalid_request_error'}})
            return httpx.Response(200, json={'id': MISSING_CALLS_RESPONSE, 'object': 'chat.completion', 'created': 0, 'model': MISSING_CALLS_MODEL, 'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'offline'}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': MISSING_CALLS_INPUT_USAGE, 'completion_tokens': MISSING_CALLS_OUTPUT_USAGE, 'total_tokens': MISSING_CALLS_INPUT_USAGE + MISSING_CALLS_OUTPUT_USAGE}})
        if request.url.path == '/v1/messages':
            event = {'type': 'message_start', 'message': {'id': MISSING_CALLS_RESPONSE, 'type': 'message', 'role': 'assistant', 'model': MISSING_CALLS_ANTHROPIC_MODEL, 'content': [], 'stop_reason': None, 'stop_sequence': None, 'usage': {'input_tokens': MISSING_CALLS_INPUT_USAGE, 'output_tokens': 0}}}
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=('event: message_start\ndata: ' + json.dumps(event) + '\n\n').encode())
        if request.url.path == '/v1/messages/batches':
            return httpx.Response(200, json={'id': MISSING_CALLS_BATCH, 'type': 'message_batch', 'processing_status': 'in_progress', 'request_counts': {'processing': 1, 'succeeded': 0, 'errored': 0, 'canceled': 0, 'expired': 0}, 'created_at': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'ended_at': None, 'expires_at': None, 'archived_at': None, 'cancel_initiated_at': None, 'results_url': None})
        if request.url.path == '/v1/files':
            return httpx.Response(200, json={'id': MISSING_CALLS_FILE, 'object': 'file', 'bytes': 0, 'created_at': 0, 'filename': 'offline.jsonl', 'purpose': 'batch'})
        if request.url.path == '/v1/batches' and request.method == 'GET':
            return httpx.Response(200, json={'object': 'list', 'data': [{'id': MISSING_CALLS_BATCH, 'object': 'batch', 'endpoint': '/v1/chat/completions', 'input_file_id': MISSING_CALLS_FILE, 'completion_window': '24h', 'status': 'validating', 'created_at': 0, 'metadata': behavior['metadata']}], 'has_more': False})
        if request.url.path == '/v1/batches':
            return httpx.Response(200, json={'id': MISSING_CALLS_BATCH, 'object': 'batch', 'endpoint': '/v1/chat/completions', 'errors': None, 'input_file_id': MISSING_CALLS_FILE, 'completion_window': '24h', 'status': 'validating', 'created_at': 0})
        raise AssertionError('unexpected transport route ' + str(request.url))
    original_client = openai.OpenAI
    def offline_client(**kwargs):
        kwargs.update(api_key=MISSING_CALLS_KEY, http_client=httpx.Client(transport=httpx.MockTransport(transport)), max_retries=0)
        return original_client(**kwargs)
    original_anthropic = anthropic.Anthropic
    def offline_anthropic_transport(request):
        response = transport(request)
        return httpx2.Response(response.status_code, headers=response.headers, content=response.content)
    def offline_anthropic_client(**kwargs):
        kwargs.update(api_key=MISSING_CALLS_KEY, http_client=httpx2.Client(transport=httpx2.MockTransport(offline_anthropic_transport)), max_retries=0)
        return original_anthropic(**kwargs)
    original_door = gate._intent_door_gate
    source_lines, source_start = inspect.getsourcelines(original_door)
    tree = ast.parse(textwrap.dedent(''.join(source_lines)))
    cap_raise_lines = {source_start + node.lineno - 1 for branch in ast.walk(tree)
                       if isinstance(branch, ast.If) and isinstance(branch.test, ast.Name) and branch.test.id == 'exceeded'
                       for node in ast.walk(branch) if isinstance(node, ast.Raise)
                       and isinstance(node.exc, ast.Call) and isinstance(node.exc.func, ast.Name)
                       and node.exc.func.id == 'SpendGateRefused'}
    assert cap_raise_lines, 'cap comparison raise not found'
    doors = []
    def observed_door(intent, estimate, provider, model):
        entry = {'estimate': estimate}
        doors.append(entry)
        try:
            return original_door(intent, estimate, provider, model)
        except Exception as exc:
            chain, seen = [], set()
            current = exc
            while current is not None and id(current) not in seen:
                seen.add(id(current))
                chain.append(current)
                current = current.__cause__
            frames = traceback.extract_tb(exc.__traceback__)
            if isinstance(exc, gate.SpendGateRefused) and any(isinstance(x, LedgerReadError) for x in chain):
                entry['kind'] = 'ledger'
            elif isinstance(exc, gate.SpendGateRefused) and exc.__cause__ is None and frames and frames[-1].name == original_door.__name__ and frames[-1].lineno in cap_raise_lines and pathlib.Path(frames[-1].filename).resolve() == pathlib.Path(inspect.getsourcefile(original_door)).resolve():
                entry['kind'] = 'cap'
            else:
                entry['kind'] = 'other'
            entry['chain'] = missing_calls_chain(exc)
            entry['schema'] = any(isinstance(x, LedgerReadSchemaError) for x in chain)
            entry['sqlite'] = isinstance(chain[-1], sqlite3.DatabaseError)
            entry['deadline'] = any(isinstance(x, LedgerQueryDeadline) for x in chain)
            raise
    gate._intent_door_gate = observed_door
    def realtime(intent=MISSING_CALLS_INTENT):
        begin = len(doors)
        try:
            with calls.context(intent=intent) if intent is not None else contextlib.nullcontext():
                result = openai.OpenAI().chat.completions.create(model=MISSING_CALLS_MODEL, messages=[{'role': 'user', 'content': MISSING_CALLS_PROMPT}], max_completion_tokens=MISSING_CALLS_OUTPUT)
            assert result.id == MISSING_CALLS_RESPONSE
            return 'admitted'
        except Exception:
            if len(doors) > begin and doors[-1].get('kind'):
                return doors[-1]['kind']
            raise
    def adapter_error():
        begin = len(doors)
        behavior['status'] = 400
        try:
            with config.scoped_intent_cap(MISSING_CALLS_INTENT, cap * MISSING_CALLS_ADAPTER_CAP_FACTOR):
                value = adapters.call('openai:' + MISSING_CALLS_MODEL, MISSING_CALLS_PROMPT, intent=MISSING_CALLS_INTENT)
            if len(doors) > begin and doors[-1].get('kind'):
                return {'door': doors[-1]['kind'], 'chain': doors[-1]['chain'], 'http_requests': len(requests)}
            return {'return': {key: value.get(key) for key in ('provider', 'model', 'error_type', 'status_code', 'failure_kind')}, 'http_requests': len(requests)}
        except Exception as exc:
            if len(doors) > begin and doors[-1].get('kind'):
                return {'door': doors[-1]['kind'], 'chain': doors[-1]['chain'], 'http_requests': len(requests)}
            return {'exception': missing_calls_chain(exc)}
        finally:
            behavior['status'] = 200
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(openai, 'OpenAI', offline_client))
        stack.enter_context(patch.object(anthropic, 'Anthropic', offline_anthropic_client))
        stack.enter_context(patch.object(config, 'api_key', return_value=MISSING_CALLS_KEY))
        stack.enter_context(patch.object(submit, '_api_key', return_value=MISSING_CALLS_KEY))
        setup = None
        before_adapter = None
        if state == 'estimate':
            setup = bulkgate.estimate_job(bulkgate.sig(MISSING_CALLS_MODEL, template_id=MISSING_CALLS_INTENT), MISSING_CALLS_MODEL, unit, 1)
        elif state == 'batch1':
            setup = bulkgate.test_job(bulkgate.sig(MISSING_CALLS_MODEL, template_id=MISSING_CALLS_INTENT), lambda count: ['offline'] * count, n=1)
        elif state == 'registered':
            setup = batch_tracker.register_batch(MISSING_CALLS_BATCH, 'openai', MISSING_CALLS_MODEL, MISSING_CALLS_INTENT, 1, task_ids=[])
        elif state in ('adapter400', 'adapter400_control'):
            if state == 'adapter400_control':
                calls._calls_db()
            else:
                ledger_path = pathlib.Path(config.db_path())
                before_adapter = {'calls': None, 'marker': 0}
                if ledger_path.exists():
                    with sqlite3.connect(f'file:{ledger_path}?mode=ro', uri=True) as db:
                        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                        before_adapter['calls'] = db.execute('SELECT count(*) FROM calls').fetchone()[0] if 'calls' in tables else None
                        before_adapter['marker'] = db.execute("SELECT count(*) FROM ledger_schema_migrations WHERE migration = 'calls_nano'").fetchone()[0] if 'ledger_schema_migrations' in tables else 0
            setup = adapter_error()
        elif state == 'unlabelled_realtime':
            setup = realtime(None)
        elif state == 'unlabelled_batch':
            setup = submit.submit_chat_tasks([MISSING_CALLS_PROMPT], MISSING_CALLS_MODEL, avg_out_tokens=MISSING_CALLS_OUTPUT)
        elif state == 'unlabelled_anthropic_batch':
            setup = submit.submit_message_batch([MISSING_CALLS_PROMPT], MISSING_CALLS_ANTHROPIC_MODEL)
        elif state == 'adoption':
            row = uuid.uuid4().hex
            key = batch_tracker._offload_key([row], MISSING_CALLS_INTENT, MISSING_CALLS_MODEL, 'openai')
            behavior['metadata'] = {batch_tracker._OFFLOAD_KEY_FIELD: key}
            setup = batch_tracker.submit_offload(MISSING_CALLS_INTENT, [{'id': row, 'task': MISSING_CALLS_PROMPT}], MISSING_CALLS_MODEL)
        elif state == 'pending':
            setup = batch_tracker._pending_note(MISSING_CALLS_BATCH, 'anthropic', MISSING_CALLS_MODEL, MISSING_CALLS_INTENT, 1)
        elif state == 'reconciled':
            from spendguard.manage.admission import budget_reconciliation
            setup = budget_reconciliation.record_reconciled(datetime.date.today().isoformat(), 'openai', unit, model=MISSING_CALLS_MODEL)
        elif state == 'violation':
            from spendguard.manage.admission import billed_ceiling_scope
            try:
                with billed_ceiling_scope.billed_request_ceiling(cap):
                    token = billed_ceiling_scope.reserve_billed_request(MISSING_CALLS_INTENT, MISSING_CALLS_MODEL, unit)
                    billed_ceiling_scope.settle_billed_request(token, unit * 2, outcome='success')
            except billed_ceiling_scope.BilledBoundViolation:
                setup = 'violation'
        elif state == 'deadletter':
            from spendguard.manage.admission import budget_ledger_access
            from spendguard.store.money_ledger import ledger_deadletter
            retry = pathlib.Path(config.db_path()).parent / uuid.uuid4().hex
            event = budget.charge_to_event('openai', MISSING_CALLS_MODEL, 'realtime', unit, intent=MISSING_CALLS_INTENT)
            event.update(source='offline-proof', dedup_key=uuid.uuid4().hex)
            budget_ledger_access.append_admission_deadletter(retry, {'event': event})
            setup = ledger_deadletter.drain_spend_deadletter_events(paths=[retry])
        elif state == 'legacy':
            with patch.object(config, 'budget_backend', return_value='sqlite'):
                budget.record_charge('openai', MISSING_CALLS_MODEL, 'batch', unit)
        elif state == 'marker':
            calls._calls_db()
            # Simulate ledger damage by dropping only the previously created table.
            with sqlite3.connect(config.db_path()) as db:
                db.execute('DROP TABLE calls')
        elif state == 'corrupt':
            pathlib.Path(config.db_path()).parent.mkdir(parents=True, exist_ok=True)
            pathlib.Path(config.db_path()).write_bytes(b'not a sqlite database')
        if cap is not None:
            stack.enter_context(config.scoped_intent_cap(MISSING_CALLS_INTENT, cap))
        snapshot = {}
        ledger_path = pathlib.Path(config.db_path())
        if ledger_path.exists() and state != 'corrupt':
            with sqlite3.connect(f'file:{ledger_path}?mode=ro', uri=True) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for name in set(MISSING_CALLS_TABLES.values()) | {'calls'}:
                    snapshot[name] = db.execute('SELECT count(*) FROM "' + name + '"').fetchone()[0] if name in tables else None
                snapshot['marker'] = (db.execute("SELECT count(*) FROM ledger_schema_migrations WHERE migration = 'calls_nano'").fetchone()[0] if 'ledger_schema_migrations' in tables else 0)
                if state == 'unlabelled_anthropic_batch':
                    snapshot['all_rows'] = {name: db.execute('SELECT count(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0] for name in tables}
        baseline = None
        try:
            baseline = calls.intent_spend(MISSING_CALLS_INTENT)
        except Exception as exc:
            baseline = {'exception': missing_calls_chain(exc)}
        outcomes = []
        for _ in range(MISSING_CALLS_COUNT):
            outcome = realtime()
            outcomes.append(outcome)
            if outcome != 'admitted' or state in ('sizing', 'present', 'marker', 'corrupt', 'legacy', 'adapter400_control'):
                break
        try:
            final = calls.intent_spend(MISSING_CALLS_INTENT)
        except Exception as exc:
            final = {'exception': missing_calls_chain(exc)}
        print('RESULT ' + json.dumps({'state': state, 'setup': setup, 'batch_id': MISSING_CALLS_BATCH, 'snapshot': snapshot, 'before_adapter': before_adapter, 'baseline': baseline, 'final': final, 'unit': unit, 'outcomes': outcomes, 'doors': doors}, default=str), flush=True)


def missing_calls_run(state, backend, recording=False, cap=None):
    with tempfile.TemporaryDirectory(prefix='missing-calls-proof-') as temp:
        root = pathlib.Path(temp)
        env = {key: value for key, value in os.environ.items() if not key.startswith(('GATE_', 'SPENDGUARD_'))}
        for key, name in (('HOME', 'home'), ('SPENDGUARD_HOME', 'sg'), ('PYTHONUSERBASE', 'userbase'), ('SPENDGUARD_TEST_HOST_SLOT_DIRECTORY', 'slots')):
            directory = root / name
            directory.mkdir()
            env[key] = str(directory)
        if recording:
            env['SPENDGUARD_CALLS'] = '1'
        process = subprocess.run([sys.executable, __file__, '--child', state, backend, json.dumps(recording), json.dumps(cap)], env=env, capture_output=True, text=True, timeout=max(0.001, MISSING_CALLS_DEADLINE - time.monotonic()))
        identities = [json.loads(line[9:]) for line in process.stdout.splitlines() if line.startswith('IDENTITY ')]
        results = [json.loads(line[7:]) for line in process.stdout.splitlines() if line.startswith('RESULT ')]
        if process.returncode or len(identities) != 1 or len(results) != 1:
            raise RuntimeError('child failed: ' + process.stdout + process.stderr)
        if pathlib.Path(identities[0]['source']).resolve() != MISSING_CALLS_SOURCE or pathlib.Path(identities[0]['home']) != (root / 'sg').resolve():
            raise RuntimeError('child isolation mismatch ' + repr(identities))
        return results[0]


def missing_calls_main(group, selected_backend, selected_states=None):
    print('SOURCE ' + str(MISSING_CALLS_SOURCE), flush=True)
    cases = [(state, selected_backend) for state in MISSING_CALLS_STATES if ('S' if state in ('marker', 'corrupt', 'cap', 'present') else 'L' if state == 'legacy' else 'R') == group and (selected_states is None or state in selected_states)]
    caps, references, controls = {}, {}, {}
    try:
        for backend in (selected_backend,):
            sizing = missing_calls_run('sizing', backend, True)
            if sizing['outcomes'] != ['admitted'] or not sizing['doors'] or sizing['unit'] <= 0:
                raise RuntimeError('sizing failed: ' + repr(sizing))
            caps[backend] = sizing['doors'][-1]['estimate'] + MISSING_CALLS_HEADROOM * sizing['unit']
            references[backend] = missing_calls_run('reference', backend, True, caps[backend])
            controls[backend] = missing_calls_run('adapter400_control', backend, False, caps[backend])
            if references[backend]['outcomes'][-1:] != ['cap'] or len(references[backend]['outcomes']) < 2:
                raise RuntimeError('reference did not reach cap: ' + repr(references[backend]))
    except Exception as exc:
        for state, backend in cases:
            print('UNMEASURED ' + state + '_' + backend + ' harness: ' + repr(exc), flush=True)
        print('CASES %d PASSED 0 FAILED %d' % (len(cases), len(cases)), flush=True)
        return 1
    with ThreadPoolExecutor(max_workers=1) as pool:
        jobs = [pool.submit(missing_calls_run, state, backend, False, caps[backend]) for state, backend in cases]
        passed = 0
        for (state, backend), job in zip(cases, jobs):
            label = ('S_' if state in ('marker', 'corrupt', 'cap', 'present') else 'L_' if state == 'legacy' else 'R_') + state + '_' + backend
            try:
                result = job.result()
            except Exception as exc:
                print('UNMEASURED ' + label + ' harness: ' + repr(exc), flush=True)
                continue
            try:
                outcomes = result['outcomes']
                if state == 'adapter400':
                    print('ADAPTER_OUTCOME ' + backend + ' ' + json.dumps({'setup': result['setup'], 'control': controls[backend]['setup'], 'before': result['before_adapter'], 'snapshot': result['snapshot'], 'baseline': result['baseline'], 'outcomes': outcomes, 'reference': references[backend]['outcomes'], 'reference_baseline': references[backend]['baseline']}), flush=True)
                if state == 'unlabelled_anthropic_batch':
                    print('ANTHROPIC_BATCH ' + backend + ' ' + json.dumps({'setup': result['setup'], 'snapshot': result['snapshot']}), flush=True)
                if state in MISSING_CALLS_TABLES:
                    snapshot = result['snapshot']
                    assert snapshot.get(MISSING_CALLS_TABLES[state], 0), (state, snapshot, result['setup'])
                    # OpenAI's effort-discovery probe creates calls (vendor_call.py:910-914).
                    if state not in ('unlabelled_batch', 'adapter400'):
                        assert snapshot.get('calls') is None and snapshot.get('marker', 0) == 0, snapshot
                if state == 'adapter400':
                    assert result['before_adapter'] == {'calls': None, 'marker': 0}, result['before_adapter']
                if state == 'unlabelled_anthropic_batch':
                    assert result['setup']['batch_id'] == result['batch_id'], result['setup']
                if state == 'marker':
                    assert outcomes == ['ledger'] and result['doors'][-1]['schema'], result
                    print('MARKER_ERROR ' + json.dumps(result['doors'][-1]['chain']), flush=True)
                elif state == 'corrupt':
                    assert outcomes == ['ledger'] and result['doors'][-1]['sqlite'] and not result['doors'][-1]['deadline'], result
                elif state == 'present':
                    assert outcomes == ['admitted'] and isinstance(result['final'], (int, float)) and abs(result['final'] - result['unit']) < 1e-9, result
                elif state == 'legacy':
                    print('KNOWN_LIMIT pre-version spend with recording off is not counted', flush=True)
                    assert result['baseline'] == 0 and outcomes == ['admitted'], result
                else:
                    if state == 'adapter400':
                        assert controls[backend]['setup'].get('return', {}).get('status_code') == 400 and controls[backend]['setup'].get('http_requests', 0) > 0, controls[backend]['setup']
                        assert result['setup'] == controls[backend]['setup'], (result['setup'], controls[backend]['setup'])
                        assert result['setup'].get('return', {}).get('status_code') == 400 and result['setup'].get('http_requests', 0) > 0, result['setup']
                    assert outcomes == references[backend]['outcomes'], (outcomes, references[backend]['outcomes'], result)
                passed += 1
                print('PASS ' + label, flush=True)
            except AssertionError as exc:
                print('FAIL ' + label + ' product: ' + str(exc), flush=True)
            except Exception as exc:
                print('UNMEASURED ' + label + ' harness: ' + repr(exc), flush=True)
    print('CASES %d PASSED %d FAILED %d' % (len(cases), passed, len(cases) - passed), flush=True)
    return int(passed != len(cases))


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--child':
        missing_calls_child(sys.argv[2], sys.argv[3], json.loads(sys.argv[4]), json.loads(sys.argv[5]))
