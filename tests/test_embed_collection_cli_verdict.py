"""Exercise the real CLI entrypoint with an offline vendor transport."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-embed-collection-cli-verdict-")
import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from pathlib import Path

if os.environ.get("SPENDGUARD_CLI_TEST_ISOLATED") != "1":
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-cli-home-") as directory:
        root = Path(directory)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()
        env = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(root / "spendguard"),
                   SPENDGUARD_TEST_ISOLATED="1", SPENDGUARD_NO_AUTOINSTALL="1",
                   SPENDGUARD_CLI_TEST_ISOLATED="1")
        raise SystemExit(subprocess.call([sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
                                         env=env, cwd=work))

_CHILD = 'SPENDGUARD_EMBED_CLI_FIXTURE'
_INTENT = 'test:embed-cli-verdict'
_BATCH = 'batch-fixture'
_OUTPUT = 'output-fixture'
_INPUT = 'input-fixture'
_ERROR = 'error-fixture'


def run_embed_cli_fake_transport():
    from spendguard.store.call_corpus import callio

    fixture = json.loads(os.environ[_CHILD])
    if fixture.get('index_failure'):
        from spendguard.generate.execution import embed_batch_collection

        def fail_fixture_index_connect(*args, **kwargs):
            raise sqlite3.OperationalError('index unavailable')

        embed_batch_collection.sqlite3 = types.SimpleNamespace(connect=fail_fixture_index_connect,
                                                               Error=sqlite3.Error)

    class FixtureResponse:
        def __init__(self, file_id):
            self.file_id = file_id

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self):
            if self.file_id in fixture.get('unreadable', []):
                raise OSError('fixture download failed')
            yield from ((line + '\n').encode() for line in fixture['files'][self.file_id])

    batch = types.SimpleNamespace(status='completed', endpoint='/v1/embeddings',
                                  output_file_id=_OUTPUT, error_file_id=_ERROR,
                                  input_file_id=_INPUT, request_counts=None)
    client = types.SimpleNamespace(batches=types.SimpleNamespace(retrieve=lambda _: batch),
        files=types.SimpleNamespace(with_streaming_response=types.SimpleNamespace(content=FixtureResponse)))
    callio._oai_client = lambda: client
    sys.argv = [str(Path(sys.executable).with_name('spendguard')), *sys.argv[1:]]
    runpy.run_path(sys.argv[0], run_name='__main__')


if _CHILD in os.environ:
    run_embed_cli_fake_transport()
    raise SystemExit


class EmbedCliVerdictTests(unittest.TestCase):
    def test_index_failure_api_and_mcp_surfaces(self):
        from spendguard.generate.execution import embed_batch_collection
        from spendguard.interface.capability_cli_callable_generation import registered_callable_cli_commands
        from spendguard.interface.capability_surface_generation import capture_capability_tool_call
        from spendguard.store import call_corpus

        batch = types.SimpleNamespace(status='completed', endpoint='/v1/embeddings',
                                      output_file_id=_OUTPUT, error_file_id=None)
        client = types.SimpleNamespace(batches=types.SimpleNamespace(retrieve=lambda _: batch))
        broken_sqlite = types.SimpleNamespace(connect=lambda _: (_ for _ in ()).throw(
            sqlite3.OperationalError('index unavailable')), Error=sqlite3.Error)
        with patch.object(call_corpus, 'resolve__oai_client', return_value=client), \
                patch.object(embed_batch_collection, 'sqlite3', broken_sqlite):
            verdict = list(embed_batch_collection.stream_embed_batch_collection(_BATCH, intent=_INTENT))
            self.assertEqual(verdict[-1].details['reasons'][0]['code'], 'INDEX_FAILURE')
            self.assertEqual(verdict[-1].details['state'], 'INCOMPLETE')
            _, variant = registered_callable_cli_commands()['collect-embed-batch']
            with tempfile.TemporaryDirectory(prefix='spendguard-agent-index-surface-') as directory:
                destination = Path(directory) / 'result.jsonl'
                result = capture_capability_tool_call(variant, {'batch_id': _BATCH,
                    'output_path': str(destination), 'intent': _INTENT})
                self.assertIsNone(result['output_path'])
                self.assertEqual(result['state'], 'INCOMPLETE')
                self.assertEqual(result['reasons'][0]['code'], 'INDEX_FAILURE')
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_index_failure_real_cli_is_nonzero(self):
        with tempfile.TemporaryDirectory(prefix='spendguard-agent-index-cli-') as directory:
            destination = Path(directory) / 'result.jsonl'
            env = dict(os.environ, **{_CHILD: json.dumps({'index_failure': True, 'files': {}})})
            proc = subprocess.run([sys.executable, __file__, 'collect-embed-batch', '--batch-id', _BATCH,
                                   '--output-path', str(destination), '--intent', _INTENT],
                                  env=env, text=True, capture_output=True, check=False)
            self.assertNotEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
            payload = json.loads(proc.stdout)
            result = payload.get('result', payload)
            self.assertIsNone(result['output_path'])
            self.assertEqual(result['state'], 'INCOMPLETE')
            self.assertEqual(result['reasons'][0]['code'], 'INDEX_FAILURE')
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_embed_identity_shapes_and_index_failures(self):
        from spendguard.generate.execution.embed_batch_collection import stream_embed_batch_collection
        import spendguard.store.call_corpus as corpus
        import sqlite3

        original_dumps = json.dumps

        class ShapeResponse:
            def __init__(self, file_id):
                self.file_id = file_id

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_bytes(self):
                yield from ((original_dumps(row) + "\n").encode() for row in files[self.file_id])

        batch = types.SimpleNamespace(status='completed', endpoint='/v1/embeddings',
                                      output_file_id=_OUTPUT, error_file_id=_ERROR,
                                      input_file_id=_INPUT, request_counts=None)
        client = types.SimpleNamespace(batches=types.SimpleNamespace(retrieve=lambda _: batch),
            files=types.SimpleNamespace(with_streaming_response=types.SimpleNamespace(content=ShapeResponse)))
        shapes = ['text', '1', 1, 1.5, True, None, [], {}, '', 'x' * 10000, '雪']
        with patch.object(corpus, 'resolve__oai_client', return_value=client):
            for side in (_INPUT, _OUTPUT, _ERROR):
                for identity in shapes:
                    request = {'custom_id': '1', 'body': {'input': 'text'}}
                    output = {'custom_id': '1', 'response': {'status_code': 200,
                              'body': {'data': [{'index': 0, 'embedding': [1.0]}]}}}
                    error = {'custom_id': 'other', 'error': 'VENDOR_FILE_INCOMPLETE'}
                    files = {_INPUT: [request], _OUTPUT: [output], _ERROR: []}
                    target = {_INPUT: request, _OUTPUT: output, _ERROR: error}[side]
                    target['custom_id'] = identity
                    if side == _ERROR:
                        files[_ERROR] = [error]
                    rows = list(stream_embed_batch_collection('fixture', intent=_INTENT))
                    if not isinstance(identity, str):
                        self.assertEqual(rows[-1].details['state'], 'INCOMPLETE', (side, identity))
                        self.assertTrue(any(info.get('row') == target for _, _, info in rows[:-1]), (side, identity, rows))
                    if side == _INPUT and identity == '1':
                        files[_INPUT].append(dict(request))
                        duplicate = list(stream_embed_batch_collection('fixture', intent=_INTENT))
                        self.assertEqual(duplicate[-1].details['state'], 'INCOMPLETE')
                        self.assertFalse(any(vector is not None for _, vector, _ in duplicate[:-1]))
            files = {_INPUT: [request], _OUTPUT: [output], _ERROR: [dict(error, custom_id=output['custom_id'])]}
            conflict = list(stream_embed_batch_collection('fixture', intent=_INTENT))
            self.assertEqual(conflict[-1].details['state'], 'INCOMPLETE')
            self.assertTrue(any(info.get('row') == files[_ERROR][0] for _, _, info in conflict[:-1]))
            huge = 10 ** 400
            output['response']['body']['data'][0]['embedding'] = [huge]
            files = {_INPUT: [dict(request, custom_id=output['custom_id'])], _OUTPUT: [output], _ERROR: []}
            overflow = list(stream_embed_batch_collection('fixture', intent=_INTENT))
            self.assertEqual(overflow[-1].details['state'], 'INCOMPLETE')
            self.assertTrue(any(info.get('row') == output for _, _, info in overflow[:-1]))
            output['response']['body']['data'][0]['embedding'] = [1.0]
            for exception in (ValueError, TypeError, OverflowError, RecursionError, MemoryError):
                with self.subTest(interpreter_exception=exception.__name__), \
                        patch('spendguard.generate.execution.embed_batch_row_judgment._validate_embed_vectors',
                              side_effect=exception('vendor row fixture')):
                    failure = list(stream_embed_batch_collection('fixture', intent=_INTENT))
                    self.assertEqual(failure[-1].details['state'], 'INCOMPLETE')
                    self.assertTrue(any(info.get('error') == 'ROW_INTERPRETATION_FAILURE' and
                                        info.get('row') == output for _, _, info in failure[:-1]))
            output['serialization_fixture'] = True
            def fail_vendor_serialization(value, *args, **kwargs):
                if isinstance(value, dict) and value.get('serialization_fixture'):
                    raise RecursionError('serialization fixture')
                return original_dumps(value, *args, **kwargs)

            with patch('spendguard.generate.execution.embed_batch_indexing.json.dumps',
                       side_effect=fail_vendor_serialization):
                failure = list(stream_embed_batch_collection('fixture', intent=_INTENT))
            self.assertEqual(failure[-1].details['state'], 'INCOMPLETE')
            self.assertTrue(any(info.get('error') == 'ROW_SERIALIZATION_FAILURE' and
                                json.loads(info['row']) == output for _, _, info in failure[:-1]))
            output.pop('serialization_fixture')
            files[_INPUT][0]['serialization_fixture'] = True
            with patch('spendguard.generate.execution.embed_batch_indexing.json.dumps',
                       side_effect=fail_vendor_serialization):
                failure = list(stream_embed_batch_collection('fixture', intent=_INTENT))
            self.assertEqual(failure[-1].details['state'], 'INCOMPLETE')
            self.assertTrue(any(info.get('error') == 'INVALID_REQUEST_ROW' and
                                json.loads(info['row']) == files[_INPUT][0] for _, _, info in failure[:-1]))
            with patch('spendguard.generate.execution.embed_batch_collection.sqlite3.connect',
                       side_effect=sqlite3.OperationalError('index fixture')):
                failure = list(stream_embed_batch_collection('fixture', intent=_INTENT))
            self.assertEqual(failure[-1].details['reasons'][0]['code'], 'INDEX_FAILURE')
            self.assertEqual(len(failure), 1)
            real_connect = sqlite3.connect

            class FailingIndex:
                def __init__(self):
                    self.connection = real_connect('')

                def execute(self, statement, *args):
                    if statement.startswith('INSERT INTO submitted'):
                        raise sqlite3.OperationalError('index write fixture')
                    return self.connection.execute(statement, *args)

                def close(self):
                    self.connection.close()

            with patch('spendguard.generate.execution.embed_batch_collection.sqlite3.connect',
                       side_effect=lambda _: FailingIndex()):
                failure = list(stream_embed_batch_collection('fixture', intent=_INTENT))
            self.assertEqual(failure[-1].details['reasons'][0]['code'], 'INDEX_FAILURE')
            self.assertEqual(len(failure), 1)

    def test_unsupported_shapes_match_across_surfaces(self):
        from spendguard.generate.execution.embeddings import collect_embed_batch
        from spendguard.interface.capability_cli_callable_generation import registered_callable_cli_commands
        from spendguard.interface.capability_surface_generation import capture_capability_tool_call
        from spendguard.store import call_corpus

        request = {'custom_id': 'one', 'body': {'input': 'text'}}
        output = {'custom_id': 'one', 'response': {'status_code': 200,
                  'body': {'data': [{'index': 0, 'embedding': [1.0]}]}}}
        cases = [
            (dict(request, body={'input': [1, 2]}), output, 'UNSUPPORTED_INPUT_TOKEN_ARRAYS'),
            (dict(request, body={'input': [[1, 2], [3]]}), output, 'UNSUPPORTED_INPUT_TOKEN_ARRAYS'),
            (request, dict(output, response={'status_code': 200, 'body': {'data': [
                {'index': 0, 'embedding': 'AAAAAA=='}]}}), 'UNSUPPORTED_VECTOR_ENCODING'),
            (dict(request, body={'input': 'text', 'encoding_format': 'base64'}), output,
             'UNSUPPORTED_VECTOR_ENCODING'),
        ]
        for submitted, returned, reason in cases:
            with self.subTest(submitted=submitted, returned=returned), \
                    tempfile.TemporaryDirectory(prefix='spendguard-agent-unsupported-') as directory:
                files = {_INPUT: [json.dumps(submitted)], _OUTPUT: [json.dumps(returned)], _ERROR: []}
                class UnsupportedResponse:
                    def __init__(self, file_id):
                        self.file_id = file_id

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return False

                    def iter_bytes(self, payloads=files):
                        yield from ((line + "\n").encode() for line in payloads[self.file_id])

                batch = types.SimpleNamespace(status='completed', endpoint='/v1/embeddings',
                    output_file_id=_OUTPUT, error_file_id=_ERROR, input_file_id=_INPUT, request_counts=None)
                client = types.SimpleNamespace(batches=types.SimpleNamespace(retrieve=lambda _, value=batch: value),
                    files=types.SimpleNamespace(with_streaming_response=types.SimpleNamespace(content=UnsupportedResponse)))
                root = Path(directory)
                with patch.object(call_corpus, 'resolve__oai_client', return_value=client):
                    api_rows = list(collect_embed_batch(_BATCH, intent=_INTENT))
                    expected = api_rows[-1].details
                    _, variant = registered_callable_cli_commands()['collect-embed-batch']
                    mcp = capture_capability_tool_call(variant, {'batch_id': _BATCH,
                        'output_path': str(root / 'mcp'), 'intent': _INTENT})
                env = dict(os.environ, **{_CHILD: json.dumps({'files': files})})
                proc = subprocess.run([sys.executable, __file__, 'collect-embed-batch', '--batch-id', _BATCH,
                                       '--output-path', str(root / 'cli'), '--intent', _INTENT],
                                      env=env, text=True, capture_output=True, check=False)
                self.assertNotEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
                cli_payload = json.loads(proc.stdout)
                cli = cli_payload.get('result', cli_payload)
                self.assertEqual(expected['state'], 'INCOMPLETE')
                self.assertIn(reason, [item['code'] for item in expected['reasons']])
                self.assertEqual(expected['counts']['anomalies'], 0)
                self.assertEqual(expected['counts'][reason.lower()], 1)
                self.assertFalse(any(vector is not None for _, vector, _ in api_rows[:-1]))
                for surface in (mcp.get('result', mcp), cli):
                    self.assertIn('state', surface, surface)
                    self.assertEqual(surface['state'], expected['state'])
                    self.assertEqual(surface['reasons'], expected['reasons'])
                    self.assertEqual(surface['counts'], expected['counts'])

    def test_unsupported_boundary_is_in_cli_help(self):
        proc = subprocess.run([sys.executable, __file__, 'collect-embed-batch', '--help'],
                              env=dict(os.environ, **{_CHILD: json.dumps({'files': {}})}),
                              text=True, capture_output=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for term in ('string-array', 'float vectors', 'UNSUPPORTED_INPUT_TOKEN_ARRAYS',
                     'UNSUPPORTED_VECTOR_ENCODING'):
            self.assertIn(term, proc.stdout)

    def test_real_entrypoint_reports_collection_verdict(self):
        submitted = {'custom_id': 'one', 'body': {'input': 'text'}}
        output = {'custom_id': 'one', 'response': {'status_code': 200,
                  'body': {'data': [{'index': 0, 'embedding': [1.0]}]}}}
        cases = {
            'complete': ([output], [], [submitted], []),
            'duplicate': ([output, output], [], [submitted], []),
            'conflict': ([output], [{'custom_id': 'one', 'error': 'failure'}], [submitted], []),
            'unsubmitted': ([output], [], [], []),
            'missing': ([], [], [submitted], []),
            'unreadable': ([output], [], [submitted], [_ERROR]),
            'output_unreadable': ([output], [], [submitted], [_OUTPUT]),
            'unknown': ([output], [], [submitted], [_INPUT]),
            'status': ([dict(output, response={'body': output['response']['body']})], [], [submitted], []),
            'malformed': (['not-json'], [], [submitted], []),
            'indexes': ([dict(output, response={'status_code': 200, 'body': {'data': [
                {'index': 1, 'embedding': [1.0]}]}})], [], [submitted], []),
            'count': ([output], [], [dict(submitted, body={'input': ['one', 'two']})], []),
        }
        for name, (outputs, errors, inputs, unreadable) in cases.items():
            with self.subTest(reason=name), tempfile.TemporaryDirectory(prefix='spendguard-agent-cli-') as directory:
                destination = Path(directory) / 'result.jsonl'
                files = {_OUTPUT: outputs, _ERROR: errors, _INPUT: inputs}
                fixture = {'files': {key: [json.dumps(row) if not isinstance(row, str) else row
                                          for row in rows] for key, rows in files.items()},
                           'unreadable': unreadable}
                env = dict(os.environ, SPENDGUARD_HOME=directory, SPENDGUARD_TEST_ISOLATED='1',
                           SPENDGUARD_NO_AUTOINSTALL='1', **{_CHILD: json.dumps(fixture)})
                proc = subprocess.run([sys.executable, __file__, 'collect-embed-batch', '--batch-id', _BATCH,
                                       '--output-path', str(destination), '--intent', _INTENT],
                                      env=env, text=True, capture_output=True, check=False)
                self.assertEqual(proc.returncode == 0, name == 'complete', (proc.stdout, proc.stderr))
                payload = json.loads(proc.stdout)
                result = payload.get('result', payload)
                self.assertEqual(Path(result['output_path']) == destination, name == 'complete')
                self.assertTrue(Path(result['output_path']).is_file())


if __name__ == '__main__':
    from spendguard.store.configuration.capability_catalog_settings import CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY

    # Case-specific spendguard homes isolate their ledgers; share only the
    # generated, content-addressed catalogue across the subprocesses.
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-cli-catalog-') as catalog:
        with patch.dict(os.environ, {CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY: catalog}):
            unittest.main(verbosity=2)
