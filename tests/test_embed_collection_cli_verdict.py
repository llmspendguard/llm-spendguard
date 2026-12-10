"""Exercise the real CLI entrypoint with an offline vendor transport."""
import json
import os
import runpy
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

_CHILD = 'SPENDGUARD_EMBED_CLI_FIXTURE'
_INTENT = 'test:embed-cli-verdict'
_BATCH = 'batch-fixture'
_OUTPUT = 'output-fixture'
_INPUT = 'input-fixture'
_ERROR = 'error-fixture'


def run_embed_cli_fake_transport():
    from spendguard.store.call_corpus import callio

    fixture = json.loads(os.environ[_CHILD])

    class FixtureResponse:
        def __init__(self, file_id):
            self.file_id = file_id

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_lines(self):
            if self.file_id in fixture.get('unreadable', []):
                raise OSError('fixture download failed')
            yield from fixture['files'][self.file_id]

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
    unittest.main(verbosity=2)
