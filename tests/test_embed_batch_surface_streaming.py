"""The generated file surfaces consume embedding rows once without materializing them."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-embed-batch-surface-streaming-")
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

if os.environ.get("SPENDGUARD_SURFACE_TEST_CHILD") != "1":
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-surface-home-") as directory:
        root = Path(directory)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()
        env = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(root / "spendguard"),
                   SPENDGUARD_TEST_ISOLATED="1", SPENDGUARD_NO_AUTOINSTALL="1", SPENDGUARD_SURFACE_TEST_CHILD="1")
        raise SystemExit(subprocess.call([sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
                                         env=env, cwd=work))

from spendguard import adapters  # noqa: E402, F401 — initialize execution resolvers
from spendguard.interface.capability_cli_callable_generation import registered_callable_cli_commands  # noqa: E402
from spendguard.interface.capability_surface_generation import capture_capability_tool_call  # noqa: E402
from spendguard.store.call_corpus import EmbedCollectionIndexFailure  # noqa: E402
from spendguard.store.call_corpus.batch_result_interpretation import EmbedCollectionVerdict  # noqa: E402


def verify_embed_batch_file_surface_streaming():
    """The registered writer produces each row and reports its path and count."""
    _, variant = registered_callable_cli_commands()['collect-embed-batch']
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-surface-') as directory:
        destination = Path(directory) / 'vectors.jsonl'
        observed = []
        real_fdopen = os.fdopen
        def observe_staging_file(*args, **kwargs):
            output = real_fdopen(*args, **kwargs)
            wrapper = MagicMock(wraps=output)
            wrapper.__enter__.return_value = wrapper
            wrapper.__exit__.side_effect = output.__exit__
            observed.append(wrapper)
            return wrapper
        def rows():
            yield 'one', [0.25], {'usage': {'input_tokens': 1}}
            assert observed[0].write.call_count == 1
            assert not destination.exists()
            for marker in ('COLLECTION_VERDICT', 'MISSING_UNKNOWN', 'VENDOR_FILE_INCOMPLETE'):
                yield marker, None, {'error': marker}
            yield EmbedCollectionVerdict({'state': 'COMPLETE', 'reasons': [],
                                          'counts': {'anomalies': 0, 'missing': 0}})
        with patch('os.fdopen', side_effect=observe_staging_file), \
                patch('spendguard.generate.execution.embeddings.collect_embed_batch', return_value=rows()):
            result = capture_capability_tool_call(variant, {
                'batch_id': 'batch', 'output_path': str(destination), 'intent': 'test',
            })
        assert result == {'output_path': str(destination), 'rows': 4, 'state': 'COMPLETE',
                          'reasons': [], 'counts': {'anomalies': 0, 'missing': 0}}
        content = [json.loads(line) for line in destination.read_text().splitlines()]
        assert content == [
            {'custom_id': 'one', 'vector': [0.25], 'info': {'usage': {'input_tokens': 1}}},
            *[{'custom_id': marker, 'vector': None, 'info': {'error': marker}}
              for marker in ('COLLECTION_VERDICT', 'MISSING_UNKNOWN', 'VENDOR_FILE_INCOMPLETE')],
        ]


def verify_embed_batch_missing_verdict_cannot_publish():
    """A stream without a COMPLETE verdict cannot claim the final name."""
    _, variant = registered_callable_cli_commands()['collect-embed-batch']
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-no-verdict-') as directory:
        destination = Path(directory) / 'vectors.jsonl'
        rows = iter([('one', [0.25], {})])
        with patch('spendguard.generate.execution.embeddings.collect_embed_batch', return_value=rows):
            try:
                result = capture_capability_tool_call(variant, {
                    'batch_id': 'batch', 'output_path': str(destination), 'intent': 'test',
                })
            except (RuntimeError, ValueError):
                pass
            else:
                assert Path(result['output_path']) != destination, result
        assert not destination.exists()


def verify_embed_batch_late_index_failure_cleans_staging():
    _, variant = registered_callable_cli_commands()['collect-embed-batch']
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-late-index-') as directory:
        destination = Path(directory) / 'vectors.jsonl'

        def failing_rows():
            yield 'one', [0.25], {}
            raise EmbedCollectionIndexFailure('index read failed')

        with patch('spendguard.generate.execution.embeddings.collect_embed_batch', return_value=failing_rows()):
            result = capture_capability_tool_call(variant, {
                'batch_id': 'batch', 'output_path': str(destination), 'intent': 'test',
            })
        assert result['state'] == 'INCOMPLETE'
        assert result['reasons'][0]['code'] == 'INDEX_FAILURE'
        assert result['output_path'] is None
        assert list(Path(directory).iterdir()) == []


if __name__ == '__main__':
    verify_embed_batch_file_surface_streaming()
    verify_embed_batch_missing_verdict_cannot_publish()
    verify_embed_batch_late_index_failure_cleans_staging()
    print('Embedding batch file surface streams rows and reports count')
