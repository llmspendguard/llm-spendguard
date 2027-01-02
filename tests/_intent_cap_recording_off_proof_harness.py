"""Offline proof that intent caps count metered spend without content recording."""
import ast
import contextlib
import importlib.util
import inspect
import textwrap
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
import warnings
import types

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-intent-cap-counts-metered-spend-with-recording-off-', enabled='--child' not in sys.argv)

from spendguard.store.call_corpus.content_retention import (
    CONTENT_BODY_REFERENCE_PREFIX,
    CONTENT_RETENTION_TABLE,
    read_retained_call_content,
)
from spendguard.store.reference_data import model_catalog

SPENDGUARD_SOURCE = pathlib.Path(importlib.util.find_spec('spendguard').origin).resolve()
COMPRESSION_PATH = SPENDGUARD_SOURCE.parent / 'store' / 'call_corpus' / 'content_compression.py'
COMPRESSION_SPEC = importlib.util.spec_from_file_location('proof_content_compression', COMPRESSION_PATH)
COMPRESSION_MODULE = importlib.util.module_from_spec(COMPRESSION_SPEC)
COMPRESSION_SPEC.loader.exec_module(COMPRESSION_MODULE)
decompress_retained_text = COMPRESSION_MODULE.decompress_retained_text
COMPRESSED_TEXT_PREFIX = COMPRESSION_MODULE.COMPRESSED_TEXT_PREFIX
RUNNER_SOURCE = pathlib.Path(__file__).resolve().parent / 'test_runner.py'
RUNNER_TREE = ast.parse(RUNNER_SOURCE.read_text())
RUNNER_FILE_BUDGET = next(ast.literal_eval(node.value) for node in RUNNER_TREE.body
                          if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'FILE_BUDGET_S' for target in node.targets))
from _runner_budget_calibration import effective_runner_budget_scale
RUNNER_FILE_BUDGET *= effective_runner_budget_scale()
# Reserve half the runner's per-file budget for scheduling, reporting, and cleanup.
CHILD_TIMEOUT_BUDGET_DIVISOR = 2
CHILD_TIMEOUT_SECONDS = RUNNER_FILE_BUDGET / CHILD_TIMEOUT_BUDGET_DIVISOR
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

INTENT = 'proof:workload'
SECOND_INTENT = 'proof:second'
META_INTENT = 'spendguard:proof'
OPENAI_MODEL = model_catalog.provider_base('openai')
ANTHROPIC_MODEL = 'claude-haiku-4-5'
MAX_CALLS = 6
SEQUENCE_CALLS = 3
CAP_HEADROOM_CALLS = 2.5
LARGE_CAP_MULTIPLIER = 100
NANO_PER_DOLLAR = 1_000_000_000
OUTPUT_LIMIT = 64
USAGE_INPUT = 100
USAGE_OUTPUT = 512
EXPECTED_OUTPUT_TOKENS = 100
PROMPT = 'proof-prompt-sentinel-2f8a4186'
RESPONSE_TEXT = 'proof-output-sentinel-32ac713e'
REQUEST_ID = 'proof-request'
FAKE_API_KEY = uuid.uuid4().hex
FAKE_BATCH_ID = 'batch-' + uuid.uuid4().hex
PROOF_WORKER_LIMIT = 2
# Observed on ed5dafc0 with isolated default-backend E cases; the OpenAI batch probe creates a table.
MAIN_UNLABELLED_DEFAULT_CALLS_TABLE_PRESENT = False
# calls.py:575 uses warnings.warn without a category, whose default is UserWarning.
ATTRIBUTION_WARNING_CATEGORY = UserWarning
FAKE_INPUT_FILE_ID = 'file-' + uuid.uuid4().hex
PATHS = ('openai_batch_default_caller', 'anthropic_batch_default_caller', 'realtime_sdk', 'adapters_call_public')
RECORDING_INDEPENDENT_TEXT_STORES = {
    'call_content': ('src/spendguard/store/call_corpus/content_retention.py:122',
                     'Content retention checks its own enabled switch, independently of calls.enabled.'),
    'lane_queue': ('src/spendguard/manage/token_operations/lane_queue.py:1106,805',
                   'Queue routing writes tasks and results independently of calls.enabled.'),
}
SEQUENCES = {
    'realtime': [('realtime_sdk', INTENT)] * SEQUENCE_CALLS,
    'batch': [('openai_batch_default_caller', INTENT)] * SEQUENCE_CALLS,
    'adapters': [('adapters_call_public', INTENT)] * SEQUENCE_CALLS,
    'realtime_then_batch': [('realtime_sdk', INTENT), ('openai_batch_default_caller', INTENT)],
    'batch_then_realtime': [('openai_batch_default_caller', INTENT), ('realtime_sdk', INTENT)],
    'adapters_then_batch': [('adapters_call_public', INTENT)] * SEQUENCE_CALLS + [('openai_batch_default_caller', INTENT)],
    'second_intent': [('realtime_sdk', INTENT), ('realtime_sdk', SECOND_INTENT)],
    'meta_then_workload': [('realtime_sdk', META_INTENT), ('realtime_sdk', INTENT)],
}


def proof_exception_chain(error):
    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline
    chain, seen, pending = [], set(), [error]
    while pending:
        error = pending.pop()
        if error is None or id(error) in seen:
            continue
        seen.add(id(error))
        frames = traceback.extract_tb(error.__traceback__)
        chain.append({'type': type(error).__name__, 'message': str(error),
                      'raised': f'{frames[-1].filename}:{frames[-1].lineno}' if frames else None,
                      'budget': getattr(error, 'budget', None), 'deadline': isinstance(error, LedgerQueryDeadline)})
        pending.extend((error.__context__, error.__cause__))
    return chain


def proof_content_locations(root):
    locations = []
    sidecar_hits = []
    sentinels = {'prompt': PROMPT, 'output': RESPONSE_TEXT}
    for path in root.rglob('*'):
        if not path.is_file():
            continue
        data = path.read_bytes()
        relative = str(path.relative_to(root))
        if data.startswith(b'SQLite format 3\x00'):
            with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as connection:
                tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                for table in tables:
                    quoted = '"' + table.replace('"', '""') + '"'
                    cursor = connection.execute('SELECT * FROM ' + quoted)
                    columns = [description[0] for description in cursor.description]
                    for row in cursor:
                        retained = (read_retained_call_content(connection, row[columns.index('call_id')])
                                    if table == CONTENT_RETENTION_TABLE else None)
                        retained_columns = ('prompt_json', 'system_json', 'response_json')
                        for column, value in zip(columns, row):
                            if isinstance(value, bytes):
                                value = value.decode('utf-8', errors='replace')
                            compressed = isinstance(value, str) and value.startswith(COMPRESSED_TEXT_PREFIX)
                            decoded = decompress_retained_text(value)
                            if retained is not None and column in retained_columns:
                                compressed = compressed or (isinstance(value, str) and value.startswith(CONTENT_BODY_REFERENCE_PREFIX))
                                decoded = retained[retained_columns.index(column)]
                            for label, sentinel in sentinels.items():
                                if isinstance(decoded, str) and sentinel in decoded:
                                    location = {'file': relative, 'table': table, 'column': column, 'sentinel': label}
                                    if compressed:
                                        location['compressed'] = True
                                    if location not in locations:
                                        locations.append(location)
        else:
            for label, sentinel in sentinels.items():
                if sentinel.encode() in data:
                    hit = {'file': relative, 'table': None, 'column': None, 'sentinel': label}
                    if relative.endswith(('-wal', '-shm')):
                        sidecar_hits.append(hit)
                    else:
                        locations.append(hit)
    for hit in sidecar_hits:
        main_file = hit['file'].rsplit('-', 1)[0]
        counterparts = [item for item in locations if item['file'] == main_file
                        and item['sentinel'] == hit['sentinel']]
        if counterparts:
            locations.extend({**item, 'file': hit['file']} for item in counterparts)
        else:
            locations.append(hit)
    return locations


def proof_child(scenario):
    import spendguard
    spendguard.require()
    import httpx
    import httpx2
    import openai
    import anthropic
    from spendguard import config, gate, submit, models
    from spendguard.manage.admission import admission_accessors
    from spendguard.store.reference_data import pricing
    from spendguard.generate.execution import adapters
    from spendguard.generate.spend_capture import realtime_spend_recorder
    from spendguard.store.call_corpus import calls
    from spendguard.store.spend_search.ledger_read_contracts import LedgerReadError
    for key in ('GATE_ALLOW', 'GATE_DISABLE', 'SPENDGUARD_NO_LEDGER'):
        if key in os.environ and not (key == 'SPENDGUARD_NO_LEDGER' and scenario.get('no_ledger')):
            raise AssertionError('bypass environment: ' + key)
    identity = {'source': spendguard.__file__, 'home': str(pathlib.Path(config.db_path()).parent.resolve())}
    print('IDENTITY ' + json.dumps(identity), flush=True)
    def configure(settings):
        if scenario['backend'] == 'sqlite':
            settings.setdefault('budget', {})['backend'] = 'sqlite'
        if scenario.get('cap') is not None and scenario.get('cap_source') == 'config' and not scenario.get('cap_after_first'):
            settings.setdefault('caps', {}).setdefault('intent_caps', {}).update({INTENT: scenario['cap'], SECOND_INTENT: scenario['cap']})
        if scenario.get('cap') is not None and scenario.get('cap_source') == 'family':
            settings.setdefault('caps', {}).setdefault('intent_caps', {})[INTENT.rsplit(':', 1)[0] + ':*'] = scenario['cap']
        if scenario.get('disable_retention'):
            settings.setdefault('content_retention', {})['enabled'] = False
            settings.setdefault('advisor', {})['route_through_queue'] = False
        if scenario.get('store_prompts'):
            settings.setdefault('calls', {})['store_prompts'] = True
    if scenario['backend'] == 'sqlite' or (scenario.get('cap') is not None and scenario.get('cap_source') in ('config', 'family')) or scenario.get('store_prompts') or scenario.get('disable_retention'):
        config.save_config(configure, reason='offline proof')
    gate.install(register_interpreter=False)
    original_door = gate._intent_door_gate
    door_source, door_start = inspect.getsourcelines(original_door)
    door_tree = ast.parse(textwrap.dedent(''.join(door_source)))
    cap_raise_lines = {door_start + node.lineno - 1 for branch in ast.walk(door_tree)
                       if isinstance(branch, ast.If) and isinstance(branch.test, ast.Name) and branch.test.id == 'exceeded'
                       for node in ast.walk(branch) if isinstance(node, ast.Raise)
                       and isinstance(node.exc, ast.Call) and isinstance(node.exc.func, ast.Name)
                       and node.exc.func.id == 'SpendGateRefused'}
    assert cap_raise_lines, 'cap comparison raise not found'
    doors = []
    opt_out_refusals = []
    original_opt_out_refusal = getattr(gate, 'refuse_opted_out_capped_intent', None)
    if original_opt_out_refusal is not None:
        def observe_opt_out_refusal(*args, **kwargs):
            try:
                return original_opt_out_refusal(*args, **kwargs)
            except gate.SpendGateRefused as exc:
                frames = traceback.extract_tb(exc.__traceback__)
                raised = frames[-1] if frames else None
                if (raised and raised.name == original_opt_out_refusal.__name__
                        and pathlib.Path(raised.filename).resolve() == pathlib.Path(inspect.getsourcefile(original_opt_out_refusal)).resolve()):
                    opt_out_refusals.append({'exception_id': id(exc), 'chain': proof_exception_chain(exc)})
                raise
        gate.refuse_opted_out_capped_intent = observe_opt_out_refusal
    def observe_door(intent, estimate, provider, model):
        item = {'intent': intent, 'estimate': estimate}
        doors.append(item)
        started = time.monotonic()
        try:
            return original_door(intent, estimate, provider, model)
        except Exception as exc:
            item['exception_id'] = id(exc)
            item['chain'] = proof_exception_chain(exc)
            pending, seen = [exc], set()
            ledger_error = False
            while pending:
                current = pending.pop()
                if current is None or id(current) in seen:
                    continue
                seen.add(id(current))
                ledger_error |= isinstance(current, LedgerReadError)
                pending.append(current.__cause__)
            frames = traceback.extract_tb(exc.__traceback__)
            raised = frames[-1] if frames else None
            if isinstance(exc, gate.SpendGateRefused) and ledger_error:
                item['kind'] = 'ledger'
            elif (isinstance(exc, gate.SpendGateRefused) and exc.__cause__ is None and raised
                  and pathlib.Path(raised.filename).resolve() == pathlib.Path(inspect.getsourcefile(original_door)).resolve()
                  and raised.name == original_door.__name__ and raised.lineno in cap_raise_lines):
                item['kind'] = 'cap'
            else:
                item['kind'] = 'other:' + json.dumps(item['chain'], sort_keys=True)
            raise
        finally:
            item['elapsed'] = time.monotonic() - started
    gate._intent_door_gate = observe_door
    requests = []
    def handler(request, transport_module=httpx):
        requests.append(request.url.path)
        path = request.url.path
        if path == '/v1/chat/completions':
            payload = json.loads(request.content)
            output = min(USAGE_OUTPUT, payload.get('max_completion_tokens') or payload.get('max_tokens') or USAGE_OUTPUT)
            usage = {'prompt_tokens': USAGE_INPUT, 'completion_tokens': output, 'total_tokens': USAGE_INPUT + output}
            if scenario.get('unit_surface') == 'tool_fee':
                usage['server_tool_use'] = {'web_search_requests': 1}
            return transport_module.Response(200, json={'id': REQUEST_ID, 'object': 'chat.completion', 'created': 0, 'model': OPENAI_MODEL, 'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': RESPONSE_TEXT}, 'finish_reason': 'stop'}], 'usage': usage})
        if path == '/v1/files':
            return transport_module.Response(200, json={'id': FAKE_INPUT_FILE_ID, 'object': 'file', 'bytes': 0, 'created_at': 0, 'filename': 'fixture.jsonl', 'purpose': 'batch'})
        if path == '/v1/batches':
            return transport_module.Response(200, json={'id': FAKE_BATCH_ID, 'object': 'batch', 'endpoint': '/v1/chat/completions', 'errors': None, 'input_file_id': FAKE_INPUT_FILE_ID, 'completion_window': '24h', 'status': 'validating', 'created_at': 0})
        if path == '/v1/messages':
            if not json.loads(request.content).get('stream'):
                return transport_module.Response(200, json={'id': REQUEST_ID, 'type': 'message', 'role': 'assistant', 'model': ANTHROPIC_MODEL, 'content': [{'type': 'text', 'text': RESPONSE_TEXT}], 'stop_reason': 'end_turn', 'stop_sequence': None, 'usage': {'input_tokens': USAGE_INPUT, 'output_tokens': USAGE_OUTPUT}})
            event = {'type': 'message_start', 'message': {'id': REQUEST_ID, 'type': 'message', 'role': 'assistant', 'model': ANTHROPIC_MODEL, 'content': [], 'stop_reason': None, 'stop_sequence': None, 'usage': {'input_tokens': USAGE_INPUT, 'output_tokens': 0}}}
            return transport_module.Response(200, headers={'content-type': 'text/event-stream'}, text='event: message_start\ndata: ' + json.dumps(event) + '\n\nevent: message_stop\ndata: {"type":"message_stop"}\n\n')
        if path == '/v1/messages/batches':
            return transport_module.Response(200, json={'id': FAKE_BATCH_ID, 'type': 'message_batch', 'processing_status': 'in_progress', 'request_counts': {'processing': 1, 'succeeded': 0, 'errored': 0, 'canceled': 0, 'expired': 0}, 'created_at': '2026-01-01T00:00:00Z', 'expires_at': '2026-01-02T00:00:00Z', 'archived_at': None, 'cancel_initiated_at': None, 'ended_at': None, 'results_url': None})
        raise AssertionError('unexpected offline transport route: ' + str(request.url))
    openai_client, anthropic_client = openai.OpenAI, anthropic.Anthropic
    def openai_factory(**kwargs):
        kwargs.update(api_key=FAKE_API_KEY, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
        return openai_client(**kwargs)
    def anthropic_factory(**kwargs):
        kwargs.update(api_key=FAKE_API_KEY, http_client=httpx2.Client(transport=httpx2.MockTransport(lambda request: handler(request, httpx2))))
        return anthropic_client(**kwargs)
    outcomes = []
    reads = []
    captured_warnings = []
    warning_records = []
    warning_origin_by_record = {}
    batch_gap_payloads = []
    writer_outcomes = []
    price_outcomes = []
    original_price = pricing.price
    def observe_proof_price(*args, **kwargs):
        try:
            return original_price(*args, **kwargs)
        except Exception as exc:
            price_outcomes.append(type(exc).__name__)
            raise
    original_writer = admission_accessors.resolve_record_metered_success_for_intent_caps
    def observe_proof_metered_writer(*args, **kwargs):
        try:
            result = original_writer(*args, **kwargs)
        except Exception as exc:
            writer_outcomes.append(type(exc).__name__)
            raise
        writer_outcomes.append('returned')
        return result
    original_warn = warnings.warn
    def observe_warning(*args, **kwargs):
        frames = inspect.stack()
        origin = next((frame.function for frame in frames
                       if pathlib.Path(frame.filename).resolve().is_relative_to(SPENDGUARD_SOURCE.parent)), None)
        prior = len(warning_records)
        try:
            return original_warn(*args, **kwargs)
        finally:
            for record in warning_records[prior:]:
                warning_origin_by_record[id(record)] = origin
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(openai, 'OpenAI', openai_factory))
        stack.enter_context(patch.object(anthropic, 'Anthropic', anthropic_factory))
        stack.enter_context(patch.object(submit, '_api_key', return_value=FAKE_API_KEY))
        stack.enter_context(patch.object(config, 'api_key', return_value=FAKE_API_KEY))
        if scenario.get('unit_surface') == 'tool_fee':
            stack.enter_context(patch.object(realtime_spend_recorder, '_tool_fee_count', return_value=1))
        if scenario.get('allow'):
            stack.enter_context(patch.dict(os.environ, {'GATE_ALLOW': '1'}))
        if scenario.get('batch_calls_failure'):
            original_deadletter_append = admission_accessors.resolve_append_admission_deadletter
            def observe_batch_gap_append(path, payload):
                batch_gap_payloads.append(dict(payload))
                return original_deadletter_append(path, payload)
            stack.enter_context(patch.object(admission_accessors, 'resolve_append_admission_deadletter', observe_batch_gap_append))
            stack.enter_context(patch.object(calls, 'record_call', side_effect=sqlite3.OperationalError('injected calls write failure')))
            stack.enter_context(patch.object(models, 'resolve_effort', return_value=None))
        if scenario.get('nonstring_intent'):
            stack.enter_context(patch.object(admission_accessors, 'resolve_record_metered_success_for_intent_caps', observe_proof_metered_writer))
        if scenario.get('extra_proof'):
            stack.enter_context(patch.object(models, 'resolve_effort', return_value=None))
            stack.enter_context(patch.object(pricing, 'price', observe_proof_price))
        if scenario.get('cap') is not None and scenario.get('cap_source') == 'scoped':
            stack.enter_context(config.scoped_intent_cap(INTENT, scenario['cap']))
            stack.enter_context(config.scoped_intent_cap(SECOND_INTENT, scenario['cap']))
        for sequence_index, (path, intent) in enumerate(scenario['sequence']):
            if sequence_index == 1 and scenario.get('cap_after_first'):
                def configure_deferred_cap(settings):
                    settings.setdefault('caps', {}).setdefault('intent_caps', {})[INTENT] = scenario['cap']
                config.save_config(configure_deferred_cap, reason='offline proof')
            first_door = len(doors)
            first_request = len(requests)
            first_opt_out_refusal = len(opt_out_refusals)
            started = time.monotonic()
            exception_chain = []
            refusal_result = None
            finished_price_estimate = None
            warning_window = contextlib.ExitStack()
            warning_origin_by_record.clear()
            if scenario.get('unlabelled'):
                warning_records = warning_window.enter_context(warnings.catch_warnings(record=True))
                if scenario.get('warning_mode') != 'observation':
                    warnings.simplefilter('always')
                    if scenario.get('warning_mode') == 'error':
                        warnings.filterwarnings('error', category=ATTRIBUTION_WARNING_CATEGORY)
                warning_window.enter_context(patch.object(warnings, 'warn', observe_warning))
            try:
                if path == 'unknown_unit_surface':
                    surface = scenario['unit_surface']
                    with (calls.context(intent=intent) if intent is not None else contextlib.nullcontext()):
                        if surface == 'tool_fee':
                            value = openai.OpenAI().chat.completions.create(model=OPENAI_MODEL, messages=[{'role': 'user', 'content': PROMPT}], max_completion_tokens=OUTPUT_LIMIT, tools=[{'type': 'web_search'}])
                        else:
                            estimator, accounting = {
                                'image': (gate._est_usd_images, gate._act_images),
                                'speech': (gate._est_usd_speech, gate._act_speech),
                                'transcription': (gate._est_usd_transcription, gate._act_transcription),
                            }[surface]
                            def offline_unit_request(_self, _surface=surface, **kwargs):
                                requests.append('/unit/' + _surface)
                                return types.SimpleNamespace(data=[object()], duration=1, usage=None)
                            wrapped = gate._wrap_rt_units(offline_unit_request, estimator, accounting, False)
                            value = wrapped(None, model=OPENAI_MODEL, input=PROMPT)
                elif path == 'accepted_batch_calls_gap':
                    entrypoint = scenario['entrypoint']
                    context_only = scenario.get('context_only', False)
                    call_intent = None if context_only else intent
                    with calls.context(intent=intent) if context_only else contextlib.nullcontext():
                        if entrypoint == 'guarded_submit':
                            prepared = submit.submit_chat_tasks([PROMPT], OPENAI_MODEL, submit=False, intent=call_intent, avg_out_tokens=EXPECTED_OUTPUT_TOKENS)
                            value = submit.guarded_submit(prepared['jsonl'], OPENAI_MODEL, None, intent=call_intent, preflight=False, avg_out_tokens=EXPECTED_OUTPUT_TOKENS)
                            if scenario.get('marker_dropped'):
                                plain = str(value)
                                formatted = f'{value}'
                                joined = '' + value
                                del value
                                assert type(plain) is str and type(formatted) is str
                                assert all(not hasattr(item, 'cap_record_missing') for item in (plain, formatted, joined))
                                refusal_result = {'batch_id': plain, 'marker_dropped': True}
                            else:
                                refusal_result = {'batch_id': str(value), 'cap_record_missing': getattr(value, 'cap_record_missing', False)}
                        elif entrypoint == 'submit_chat_tasks':
                            value = submit.submit_chat_tasks([PROMPT], OPENAI_MODEL, intent=call_intent, preflight=False, avg_out_tokens=EXPECTED_OUTPUT_TOKENS)
                            refusal_result = value
                        else:
                            value = submit.submit_message_batch([PROMPT], ANTHROPIC_MODEL, intent=call_intent, preflight=False, expected_out_tokens=EXPECTED_OUTPUT_TOKENS)
                            refusal_result = value
                elif path == 'nonstring_batch':
                    with calls.context(intent=intent):
                        value = submit.submit_chat_tasks([PROMPT], OPENAI_MODEL, avg_out_tokens=EXPECTED_OUTPUT_TOKENS)
                    assert value.get('batch_id') == FAKE_BATCH_ID, repr(value)
                elif path.startswith('unknown_'):
                    model = ('claude-' if path == 'unknown_anthropic_batch' else 'gpt-') + uuid.uuid4().hex
                    try:
                        pricing.price(model)
                    except pricing.PriceUnknownError:
                        pass
                    else:
                        raise AssertionError('harness: model unexpectedly has a price')
                    price_outcomes.clear()
                    with calls.context(intent=INTENT):
                        if path == 'unknown_realtime':
                            value = openai.OpenAI().chat.completions.create(
                                model=model, messages=[{'role': 'user', 'content': PROMPT}],
                                max_completion_tokens=OUTPUT_LIMIT)
                            estimate, basis = pricing.estimated_model_token_cost(
                                model, 'openai', value.usage.prompt_tokens, value.usage.completion_tokens)
                            finished_price_estimate = {
                                'amount_nano': round(estimate * NANO_PER_DOLLAR), 'basis': basis,
                                'in_tok': value.usage.prompt_tokens, 'out_tok': value.usage.completion_tokens}
                        elif path == 'unknown_openai_batch':
                            value = submit.submit_chat_tasks([PROMPT], model, intent=INTENT, avg_out_tokens=EXPECTED_OUTPUT_TOKENS)
                        else:
                            value = submit.submit_message_batch([PROMPT], model, intent=INTENT, expected_out_tokens=EXPECTED_OUTPUT_TOKENS)
                    if path == 'unknown_realtime':
                        assert value.id == REQUEST_ID, repr(value)
                    else:
                        assert value.get('batch_id') == FAKE_BATCH_ID, repr(value)
                        estimate = value.get('estimate') or {}
                        assert estimate.get('cost', 0) > 0, repr(value)
                        assert estimate.get('price_basis'), repr(value)
                    refusal_result = value if isinstance(value, dict) else None
                elif path == 'openai_batch_default_caller':
                    value = submit.submit_chat_tasks([PROMPT], OPENAI_MODEL, avg_out_tokens=EXPECTED_OUTPUT_TOKENS, **({} if intent is None else {'intent': intent}))
                    assert value.get('batch_id'), repr(value)
                elif path == 'anthropic_batch_default_caller':
                    value = submit.submit_message_batch([PROMPT], ANTHROPIC_MODEL, expected_out_tokens=EXPECTED_OUTPUT_TOKENS, **({} if intent is None else {'intent': intent}))
                    assert value.get('batch_id'), repr(value)
                elif path == 'realtime_sdk':
                    with (calls.context(intent=intent) if intent is not None else contextlib.nullcontext()):
                        value = openai.OpenAI().chat.completions.create(model=OPENAI_MODEL, messages=[{'role': 'user', 'content': PROMPT}], max_completion_tokens=OUTPUT_LIMIT)
                    assert value.id == REQUEST_ID, repr(value)
                elif path == 'anthropic_realtime':
                    value = anthropic.Anthropic().messages.create(model=ANTHROPIC_MODEL, messages=[{'role': 'user', 'content': PROMPT}], max_tokens=OUTPUT_LIMIT)
                    assert value.id == REQUEST_ID, repr(value)
                else:
                    value = adapters.call('openai:' + OPENAI_MODEL, PROMPT, **({} if intent is None else {'intent': intent}))
                    assert isinstance(value, dict) and not value.get('error') and value.get('text') is not None, repr(value)
                assert len(requests) > first_request, 'no fake provider request'
                outcome = 'admitted'
            except Exception as exc:
                exception_chain = proof_exception_chain(exc)
                hit = next((d for d in reversed(doors[first_door:]) if d.get('exception_id') == id(exc)), None)
                helper_hit = opt_out_refusals[first_opt_out_refusal:]
                if helper_hit:
                    exception_chain = helper_hit[-1]['chain']
                if hit is None and isinstance(exc, AssertionError):
                    hit = next((d for d in reversed(doors[first_door:]) if d.get('kind')), None)
                outcome = 'opt_out_cap' if helper_hit else hit['kind'] if hit else 'other:' + type(exc).__name__ + ':' + str(exc)
            finally:
                warning_window.close()
                for warning in warning_records:
                    filename = pathlib.Path(warning.filename).resolve()
                    try:
                        relative = str(filename.relative_to(SPENDGUARD_SOURCE.parent))
                    except ValueError:
                        relative = str(filename)
                    origin = warning_origin_by_record.get(id(warning)) or relative
                    captured_warnings.append({'category': warning.category.__name__,
                                              'filename': str(filename), 'lineno': warning.lineno,
                                              'message': str(warning.message),
                                              'comparison_key': [warning.category.__name__, relative, origin],
                                              'deprecation': issubclass(warning.category, DeprecationWarning)})
                warning_records = []
            elapsed = time.monotonic() - started
            read_started = time.monotonic()
            try:
                spend = None if scenario.get('no_ledger') or scenario.get('nonstring_intent') else round(calls.intent_spend(intent) * NANO_PER_DOLLAR)
            except Exception as exc:
                spend = 'error:' + type(exc).__name__
                reads.append({'path': path, 'intent': intent, 'elapsed': time.monotonic() - read_started, 'chain': proof_exception_chain(exc)})
            outcomes.append({'path': path, 'intent': intent, 'outcome': outcome, 'elapsed': elapsed, 'chain': exception_chain, 'spend': spend, 'doors': doors[first_door:], 'request_count': len(requests) - first_request, 'writer_outcomes': list(writer_outcomes), 'price_outcomes': list(price_outcomes), 'refusal_result': refusal_result, 'finished_price_estimate': finished_price_estimate})
            if scenario.get('stop_on_refusal') and outcome != 'admitted':
                break
    db = pathlib.Path(config.db_path())
    rows = []
    estimate_rows = []
    table_present = False
    if db.exists():
        with sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True) as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='calls'").fetchone():
                table_present = True
                rows = [list(row) for row in connection.execute('SELECT intent, cost_nano, prompt_hash, prompt_snip, output_snip FROM calls')]
                if any(path == 'unknown_realtime' for path, _ in scenario['sequence']):
                    connection.row_factory = sqlite3.Row
                    estimate_rows = [dict(row) for row in connection.execute(
                        'SELECT id, cost, cost_basis, kind, in_tok, out_tok FROM calls')]
    realtime_records = ([json.loads(line) for line in realtime_spend_recorder.RT_LOG.read_text().splitlines()]
                        if any(path == 'unknown_realtime' for path, _ in scenario['sequence']) else [])
    final_spend = {}
    for intent in (set() if scenario.get('no_ledger') or scenario.get('nonstring_intent') else {item[1] for item in scenario['sequence']}):
        read_started = time.monotonic()
        try:
            final_spend[intent] = round(calls.intent_spend(intent) * NANO_PER_DOLLAR)
        except Exception as exc:
            final_spend[intent] = 'error:' + type(exc).__name__
            reads.append({'path': 'final_spend', 'intent': intent, 'elapsed': time.monotonic() - read_started, 'chain': proof_exception_chain(exc)})
    print('RESULT ' + json.dumps({'outcomes': outcomes, 'rows': rows, 'estimate_rows': estimate_rows, 'realtime_records': realtime_records, 'final_spend': final_spend, 'reads': reads, 'table_present': table_present, 'warnings': captured_warnings, 'batch_gap_payloads': batch_gap_payloads, 'requests': requests}), flush=True)



def proof_run_scenario(scenario):
    with tempfile.TemporaryDirectory(prefix='intent-cap-proof-') as temporary:
        root = pathlib.Path(temporary)
        home, sg, userbase, slots = (root / name for name in ('home', 'sg', 'userbase', 'slots'))
        for directory in (home, sg, userbase, slots):
            directory.mkdir()
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(('GATE_', 'SPENDGUARD_'))}
        env.update(HOME=str(home), SPENDGUARD_HOME=str(sg), PYTHONUSERBASE=str(userbase), SPENDGUARD_TEST_HOST_SLOT_DIRECTORY=str(slots))
        if scenario.get('warning_mode') == 'error':
            env['PYTHONWARNINGS'] = 'error::' + ATTRIBUTION_WARNING_CATEGORY.__name__
        else:
            env.pop('PYTHONWARNINGS', None)
        if scenario.get('unlabelled') and not scenario['recording']:
            env['SPENDGUARD_REQUIRE_INTENT'] = '1'
        if scenario.get('no_ledger'):
            env['SPENDGUARD_NO_LEDGER'] = '1'
        if scenario['recording']:
            env['SPENDGUARD_CALLS'] = '1'
        command = [sys.executable, __file__, '--child', json.dumps(scenario)]
        result = subprocess.run(command, env=env, text=True, capture_output=True, timeout=CHILD_TIMEOUT_SECONDS)
        identities = [json.loads(line[9:]) for line in result.stdout.splitlines() if line.startswith('IDENTITY ')]
        results = [json.loads(line[7:]) for line in result.stdout.splitlines() if line.startswith('RESULT ')]
        if result.returncode or len(identities) != 1 or len(results) != 1:
            raise RuntimeError('product: child failed before results: ' + result.stdout + result.stderr)
        source = SPENDGUARD_SOURCE
        if pathlib.Path(identities[0]['source']).resolve() != source or pathlib.Path(identities[0]['home']) != sg.resolve():
            raise AssertionError('harness isolation mismatch: ' + repr(identities))
        results[0]['stderr'] = result.stderr
        results[0]['observation'] = scenario.get('observation', False)
        results[0]['backend'] = scenario['backend']
        results[0]['locations'] = proof_content_locations(root)
        return results[0]


def proof_observe_bare_warning_error_startup():
    with tempfile.TemporaryDirectory(prefix='intent-cap-warning-observation-') as temporary:
        root = pathlib.Path(temporary)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(('GATE_', 'SPENDGUARD_'))}
        for variable, directory in (('HOME', 'home'), ('SPENDGUARD_HOME', 'sg'),
                                    ('PYTHONUSERBASE', 'userbase'),
                                    ('SPENDGUARD_TEST_HOST_SLOT_DIRECTORY', 'slots')):
            path = root / directory
            path.mkdir()
            env[variable] = str(path)
        env['PYTHONWARNINGS'] = 'error'
        command = [sys.executable, '-c', 'import spendguard; spendguard.require(); from spendguard import gate; gate.install(register_interpreter=False)']
        try:
            result = subprocess.run(command, env=env, text=True, capture_output=True,
                                    timeout=CHILD_TIMEOUT_SECONDS)
            lines = result.stderr.strip().splitlines()
            observation = {'started': result.returncode == 0,
                           'first_error': lines[-1] if result.returncode and lines else None}
        except Exception as exc:
            observation = {'started': False, 'first_error': repr(exc)}
        print('OBSERVATION bare_pythonwarnings_error_startup ' + json.dumps(observation), flush=True)


def proof_report_deadlines(name, result):
    deadline = relabelled = False
    for outcome in result['outcomes'] + result['reads']:
        for observation in [outcome] + outcome.get('doors', []):
            if any(entry.get('deadline') for entry in observation.get('chain', [])):
                budget = next(entry['budget'] for entry in observation['chain'] if entry.get('deadline'))
                observation['classification'] = 'relabelled error' if budget is not None and observation['elapsed'] < budget else 'host deadline'
                relabelled |= observation['classification'] == 'relabelled error'
                deadline |= observation['classification'] == 'host deadline'
                if observation['classification'] == 'relabelled error':
                    print('RELABELLED_ERROR ' + name + ' ' + json.dumps(observation['chain']), flush=True)
    return deadline, relabelled


def proof_case_jobs(group, backend, partition=None):
    selected_paths = (partition,) if group == 'G' and partition is not None else PATHS if partition is None else PATHS[partition::2]
    selected_sequences = SEQUENCES if partition is None or group == 'G' else dict(list(SEQUENCES.items())[partition::2])
    sizing_paths = selected_paths if group in ('A', 'G') else (PATHS if group in ('B', 'CD') else (('realtime_sdk',) if group == 'X' else ()))
    sizing_jobs = [{'sequence': [(path, INTENT)], 'backend': 'default', 'recording': True} for path in sizing_paths]
    with ThreadPoolExecutor(max_workers=PROOF_WORKER_LIMIT) as pool:
        sizes = list(pool.map(proof_run_scenario, sizing_jobs))
    sizing = {}
    for path, result in zip(sizing_paths, sizes):
        deadline, relabelled = proof_report_deadlines('sizing_' + path, result)
        if deadline:
            raise TimeoutError('sizing_' + path + ' host deadline')
        if relabelled:
            raise AssertionError('sizing_' + path + ' deadline reported before its budget elapsed')
        entries = result['outcomes']
        if len(entries) != 1 or entries[0]['outcome'] != 'admitted' or not entries[0]['doors'] or not isinstance(entries[0]['spend'], int) or entries[0]['spend'] <= 0:
            raise AssertionError('harness sizing ' + path + ': ' + repr(entries))
        sizing[path] = (entries[0]['doors'][-1]['estimate'], entries[0]['spend'] / NANO_PER_DOLLAR)
    jobs, cases = [], []
    for path in (selected_paths if group == 'A' else ()):
        for source in ('config', 'scoped'):
            estimate, amount = sizing[path]
            cap = estimate + CAP_HEADROOM_CALLS * amount
            seq = [(path, INTENT)] * MAX_CALLS
            name = 'A_' + path + '_' + source + '_' + backend
            cases.append((name, 'A', len(jobs)))
            jobs.extend({'sequence': seq, 'backend': backend, 'recording': recording, 'cap': cap, 'cap_source': source, 'stop_on_refusal': True} for recording in (True, False))
    for name, seq in (selected_sequences.items() if group == 'B' else ()):
        cap = max(estimate + LARGE_CAP_MULTIPLIER * amount for estimate, amount in sizing.values())
        cases.append(('B_' + name + '_' + backend, 'B', len(jobs)))
        jobs.extend({'sequence': seq, 'backend': backend, 'recording': recording, 'cap': cap, 'cap_source': 'config'} for recording in (True, False))
    for path in (('realtime_sdk', 'anthropic_realtime', 'openai_batch_default_caller', 'anthropic_batch_default_caller', 'adapters_call_public') if group == 'E' else ()):
        for warning_mode in ('default', 'error', 'require'):
            cases.append(('E_unlabelled_' + path + '_' + warning_mode + '_' + backend, 'E', len(jobs)))
            jobs.append({'sequence': [(path, None)] * SEQUENCE_CALLS, 'backend': backend, 'recording': False, 'unlabelled': True, 'warning_mode': warning_mode})
    if group == 'E':
        cases.append(('E_unlabelled_recording_on_' + backend, 'E', len(jobs)))
        jobs.append({'sequence': [('realtime_sdk', None)], 'backend': backend, 'recording': True,
                     'unlabelled': True, 'warning_mode': 'observation', 'observation': True})
    if group == 'G':
        cap = max(estimate + LARGE_CAP_MULTIPLIER * amount for estimate, amount in sizing.values())
        for label, intent in ((('labelled', INTENT), ('unlabelled', None)) if 'realtime_sdk' in selected_paths else ()):
            cases.append(('G_no_ledger_opt_out_' + label + '_' + backend, 'G', len(jobs)))
            jobs.append({'sequence': [('realtime_sdk', intent)], 'backend': backend, 'recording': False,
                         'cap': cap if intent else None, 'cap_source': 'config', 'unlabelled': intent is None,
                         'warning_mode': 'default', 'no_ledger': True})
        for path in selected_paths:
            for variant in ('intent', 'no_cap', 'family', 'scoped', 'counted'):
                cases.append(('G_matrix_' + path + '_' + variant + '_' + backend, 'G', len(jobs)))
                jobs.append({'sequence': [(path, INTENT)], 'backend': backend, 'recording': False,
                             'cap': None if variant == 'no_cap' else cap,
                             'cap_source': 'scoped' if variant == 'scoped' else 'family' if variant == 'family' else 'config',
                             'no_ledger': variant != 'counted'})
    if group == 'X':
        for path in ('realtime_sdk', 'nonstring_batch'):
            for label, intent in (('int', 17), ('list', [17])):
                cases.append(('X_nonstring_' + path + '_' + label, 'X', len(jobs)))
                jobs.append({'sequence': [(path, intent)], 'backend': backend, 'recording': False, 'nonstring_intent': True, 'extra_proof': True})
        for path in ('unknown_realtime', 'unknown_openai_batch', 'unknown_anthropic_batch'):
            cases.append(('X_' + path, 'X', len(jobs)))
            jobs.append({'sequence': [(path, INTENT)], 'backend': backend, 'recording': False,
                         'extra_proof': True})
    if group == 'CD':
        cases.append(('C_privacy_' + backend, 'C', len(jobs)))
        cap = max(estimate + LARGE_CAP_MULTIPLIER * amount for estimate, amount in sizing.values())
        jobs.extend([{'sequence': [('realtime_sdk', INTENT)], 'backend': backend, 'recording': False, 'cap': cap, 'cap_source': 'config'}, {'sequence': [('realtime_sdk', INTENT), ('adapters_call_public', INTENT)], 'backend': backend, 'recording': True, 'cap': cap, 'cap_source': 'config', 'store_prompts': True}])
        cases.append(('D_both_off_' + backend, 'D', len(jobs)))
        jobs.extend([{'sequence': [('realtime_sdk', INTENT), ('openai_batch_default_caller', INTENT), ('adapters_call_public', INTENT)], 'backend': backend, 'recording': False, 'cap': cap, 'cap_source': 'config', 'disable_retention': True}] * 2)
    with ThreadPoolExecutor(max_workers=PROOF_WORKER_LIMIT) as pool:
        futures = [pool.submit(proof_run_scenario, job) for job in jobs]
        results = []
        for future in futures:
            try:
                results.append(future.result())
            except Exception as exc:
                results.append(exc)
    return cases, results


def proof_check_case(kind, reference, actual):
    if isinstance(reference, Exception) or isinstance(actual, Exception):
        raise AssertionError(('product: ' if any(isinstance(item, RuntimeError) and str(item).startswith('product:') for item in (reference, actual)) else 'harness: ') + repr((reference, actual)))
    if kind == 'X':
        outcome, = actual['outcomes']
        if outcome['path'].startswith('unknown_'):
            print('UNKNOWN_PRICE_ESTIMATE ' + outcome['path'] + ' ' + json.dumps({
                'price_exceptions': outcome['price_outcomes'],
                'result': outcome['refusal_result'], 'rows': actual['rows']}), flush=True)
            if (outcome['outcome'] != 'admitted' or not outcome['request_count']
                    or 'PriceUnknownError' not in outcome['price_outcomes']
                    or not actual['rows']
                    or any(row[0] != INTENT or not isinstance(row[1], int) or row[1] <= 0
                           or any(value is not None for value in row[2:]) for row in actual['rows'])):
                raise AssertionError('product: unknown price estimate outcome ' + repr(outcome))
            if outcome['path'] == 'unknown_realtime':
                expected = outcome['finished_price_estimate']
                assert expected and expected['basis'] and expected['amount_nano'] > 0, outcome
                call, = actual['rows']
                row, = actual['estimate_rows']
                assert call[1] == expected['amount_nano'], actual
                assert outcome['spend'] == actual['final_spend'][INTENT] == expected['amount_nano'], actual
                assert row['in_tok'] == expected['in_tok'] and row['out_tok'] == expected['out_tok'], row
                assert row['cost_basis'] == 'price_estimate' and row['kind'] == 'realtime', row
                assert round(row['cost'] * NANO_PER_DOLLAR) == expected['amount_nano'], row
                telemetry, = actual['realtime_records']
                assert telemetry['calls'] == 1 and telemetry['cost'] == 0, telemetry
                assert telemetry['in_tok'] == row['in_tok'] and telemetry['out_tok'] == row['out_tok'], telemetry
        elif (outcome['outcome'] != 'admitted' or not outcome['request_count']
              or not outcome['writer_outcomes'] or any(item != 'returned' for item in outcome['writer_outcomes'])
              or actual['rows']):
            raise AssertionError('product: non-string intent outcome ' + repr(outcome))
        return
    if kind in ('E', 'G'):
        outcomes = actual['outcomes']
        name = actual['case_name']
        if kind == 'G' and (name.startswith('G_matrix_') or name.startswith('G_no_ledger_opt_out_labelled_')):
            outcome = outcomes[0]
            refusal = name.startswith('G_no_ledger_opt_out_labelled_') or any('_' + variant + '_' in name for variant in ('intent', 'family', 'scoped'))
            if refusal:
                if outcome['outcome'] != 'opt_out_cap' or outcome['request_count']:
                    raise AssertionError('product: expected opt-out cap refusal before transport ' + repr(outcome))
                message = outcome['chain'][0]['message']
                expected_message = 'SPENDGUARD_NO_LEDGER disables the ledger needed by the applicable intent cap; unset SPENDGUARD_NO_LEDGER or remove the cap.'
                if message != expected_message:
                    raise AssertionError('product: incorrect opt-out refusal message: ' + message)
                if actual['table_present'] or actual['rows']:
                    raise AssertionError('product: ledger created under opt-out')
            elif '_counted_' in name:
                if outcome['outcome'] != 'admitted' or not isinstance(outcome['spend'], int) or outcome['spend'] <= 0:
                    raise AssertionError('product: capped call was not counted ' + repr(outcome))
            elif outcome['outcome'] != 'admitted' or actual['table_present'] or actual['rows']:
                raise AssertionError('product: uncapped opt-out call changed ' + repr(outcome))
            return
        exceptions = [item['chain'] for item in outcomes if item['outcome'] != 'admitted']
        unlabelled_rows = [row for row in actual['rows'] if not row[0]]
        summary = {'responses': sum(item['outcome'] == 'admitted' for item in outcomes), 'exceptions': exceptions, 'warnings': actual['warnings'], 'stderr': actual['stderr'], 'calls_table_present': actual['table_present'], 'calls_rows': actual['rows'] if kind == 'G' else unlabelled_rows}
        if actual['observation']:
            print('OBSERVATION ' + actual['case_name'] + ' ' + json.dumps(summary), flush=True)
            if summary['responses'] != 1:
                raise AssertionError('product: opted-in caller did not receive its response ' + json.dumps(summary))
            return
        print('UNLABELLED ' + actual['case_name'] + ' ' + json.dumps(summary), flush=True)
        expected_responses = 1 if kind == 'G' else SEQUENCE_CALLS
        if (summary['responses'] != expected_responses or exceptions or unlabelled_rows
                or (kind == 'E' and any(not w['deprecation'] for w in actual['warnings']))
                or (kind == 'G' and (actual['table_present'] or actual['rows']))
                or (kind == 'E' and actual['backend'] == 'default'
                    and outcomes[0]['path'] != 'openai_batch_default_caller'
                    and actual['table_present'] != MAIN_UNLABELLED_DEFAULT_CALLS_TABLE_PRESENT)):
            raise AssertionError('product: unlabelled regression ' + json.dumps(summary))
        return
    if kind == 'C':
        default, control = reference, actual
        for sentinel in ('prompt', 'output'):
            if not any(item['table'] == 'calls' and item['sentinel'] == sentinel for item in control['locations']):
                raise AssertionError('harness: calls control did not find ' + sentinel)
            if not any(item['table'] == 'call_content' and item.get('compressed') and item['sentinel'] == sentinel for item in control['locations']):
                raise AssertionError('harness: compressed content control did not find ' + sentinel)
        if not default['rows'] or not any(row[0] == INTENT and row[1] is not None and row[1] > 0 for row in default['rows']):
            raise AssertionError('product: no cost-bearing calls row for intent')
        if (any(any(value is not None for value in row[2:]) for row in default['rows'])
                or not {item['table'] for item in default['locations']} <= RECORDING_INDEPENDENT_TEXT_STORES.keys()
                or any(item['table'] == 'calls' for item in default['locations'])):
            raise AssertionError('product: prompt or output retained with recording off')
        return
    if kind == 'D':
        for result in (reference, actual):
            if any(item['outcome'] != 'admitted' for item in result['outcomes']):
                raise AssertionError('product: both-off outcomes ' + repr(result['outcomes']))
            if (not any(row[0] == INTENT and row[1] is not None and row[1] > 0 for row in result['rows'])
                    or any(any(value is not None for value in row[2:]) for row in result['rows'])
                    or result['locations']):
                raise AssertionError('product: both-off content or missing cost row')
        return
    expected, observed = reference['outcomes'], actual['outcomes']
    if kind == 'A':
        if not expected or expected[-1]['outcome'] != 'cap' or len(expected) < 2:
            raise AssertionError('harness: reference cap refusal absent: ' + repr(expected))
        if not observed or observed[-1]['outcome'] != 'cap' or len(observed) != len(expected):
            raise AssertionError('product: outcomes ' + repr([x['outcome'] for x in observed]) + '; reference ' + repr([x['outcome'] for x in expected]))
    else:
        if any(x['outcome'] != 'admitted' for x in expected):
            raise AssertionError('harness: reference sequence ' + repr(expected))
        if any(x['outcome'] != 'admitted' for x in observed):
            raise AssertionError('product: outcomes ' + repr([x['outcome'] for x in observed]))
    if kind == 'B':
        for intent in (INTENT, SECOND_INTENT):
            if any(item['intent'] == intent and item['outcome'] == 'admitted' for item in observed):
                if not isinstance(actual['final_spend'][intent], int) or actual['final_spend'][intent] <= 0:
                    raise AssertionError('product: no positive final spend for ' + intent)
                if not any(row[0] == intent and row[1] is not None and row[1] > 0 for row in actual['rows']):
                    raise AssertionError('product: no cost-bearing calls row for ' + intent)
    if kind == 'B' and actual['final_spend'] != reference['final_spend']:
        raise AssertionError('product: final intent spend differs: ' + repr((actual['final_spend'], reference['final_spend'])))
    if (any(any(value is not None for value in row[2:]) for row in actual['rows'])
            or not {item['table'] for item in actual['locations']} <= RECORDING_INDEPENDENT_TEXT_STORES.keys()
            or any(item['table'] == 'calls' for item in actual['locations'])):
        raise AssertionError('product: prompt or output retained with recording off')
    if [x['spend'] for x in observed if x['outcome'] == 'admitted'] != [x['spend'] for x in expected if x['outcome'] == 'admitted']:
        raise AssertionError('product: prior spend differs: ' + repr(([x['spend'] for x in observed], [x['spend'] for x in expected])))


def proof_expected_case_names(group, backend, partition):
    if group == 'X':
        return ['X_nonstring_' + path + '_' + label for path in ('realtime_sdk', 'nonstring_batch') for label in ('int', 'list')] + ['X_' + path for path in ('unknown_realtime', 'unknown_openai_batch', 'unknown_anthropic_batch')]
    if group == 'A':
        return ['A_' + path + '_' + source + '_' + backend for path in (PATHS if partition is None else PATHS[partition::2]) for source in ('config', 'scoped')]
    if group == 'B':
        return ['B_' + name + '_' + backend for name in (list(SEQUENCES) if partition is None else list(SEQUENCES)[partition::2])]
    if group == 'CD':
        return ['C_privacy_' + backend, 'D_both_off_' + backend]
    if group == 'E':
        return ['E_unlabelled_' + path + '_' + mode + '_' + backend for path in ('realtime_sdk', 'anthropic_realtime', 'openai_batch_default_caller', 'anthropic_batch_default_caller', 'adapters_call_public') for mode in ('default', 'error', 'require')] + ['E_unlabelled_recording_on_' + backend]
    paths = PATHS if partition is None else (partition,)
    legacy = ['G_no_ledger_opt_out_' + label + '_' + backend for label in ('labelled', 'unlabelled')] if 'realtime_sdk' in paths else []
    return legacy + ['G_matrix_' + path + '_' + variant + '_' + backend for path in paths for variant in ('intent', 'no_cap', 'family', 'scoped', 'counted')]


def proof_run_group(group, backend, partition=None):
    print('SOURCE ' + str(SPENDGUARD_SOURCE), flush=True)
    if group == 'E':
        proof_observe_bare_warning_error_startup()
    try:
        cases, results = proof_case_jobs(group, backend, partition)
    except Exception as exc:
        names = proof_expected_case_names(group, backend, partition)
        for name in names:
            if isinstance(exc, subprocess.TimeoutExpired):
                print('UNMEASURED ' + name + ' child timeout', flush=True)
            elif isinstance(exc, TimeoutError):
                print('UNMEASURED ' + name + ' host deadline', flush=True)
            else:
                print('FAIL ' + name + ' harness: ' + str(exc), flush=True)
        print('CASES %d PASSED 0 FAILED %d' % (len(names), len(names)), flush=True)
        sys.exit(1)
    passed = 0
    for name, kind, offset in cases:
        deadline = False
        relabelled = False
        selected = results[offset:offset + (1 if kind in ('E', 'G', 'X') else 2)]
        for result in selected:
            if isinstance(result, Exception):
                continue
            found_deadline, found_relabelled = proof_report_deadlines(name, result)
            deadline |= found_deadline
            relabelled |= found_relabelled
        visible = selected if kind in ('C', 'D', 'E', 'G') else [selected[-1]]
        locations = []
        for result in visible:
            if not isinstance(result, Exception):
                locations.extend(item for item in result['locations'] if item not in locations)
        print('CONTENT_LOCATIONS ' + name + ' ' + json.dumps(locations), flush=True)
        if any(isinstance(result, subprocess.TimeoutExpired) for result in selected):
            print('UNMEASURED ' + name + ' child timeout', flush=True)
            continue
        if relabelled:
            print('FAIL ' + name + ' product: deadline reported before its stated budget elapsed', flush=True)
            continue
        if deadline:
            print('UNMEASURED ' + name + ' host deadline', flush=True)
            continue
        try:
            if kind in ('E', 'G'):
                if isinstance(selected[0], Exception):
                    print('UNLABELLED ' + name + ' ' + json.dumps({'responses': 0, 'exceptions': [{'type': type(selected[0]).__name__, 'detail': str(selected[0])}], 'warnings': [], 'calls_table_present': None, 'calls_rows': None}), flush=True)
                else:
                    selected[0]['case_name'] = name
            proof_check_case(kind, selected[0], selected[-1])
        except Exception as exc:
            print('FAIL ' + name + ' ' + str(exc), flush=True)
        else:
            passed += 1
            print('PASS ' + name, flush=True)
    print('CASES %d PASSED %d FAILED %d' % (len(cases), passed, len(cases) - passed), flush=True)
    sys.exit(passed != len(cases))

if __name__ == '__main__':
    proof_child(json.loads(sys.argv[2]))
