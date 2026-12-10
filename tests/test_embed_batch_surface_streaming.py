"""The generated file surfaces consume embedding rows once without materializing them."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

if os.environ.get("SPENDGUARD_SURFACE_TEST_CHILD") != "1":
    with tempfile.TemporaryDirectory(prefix="spendguard-surface-home-") as home:
        env = dict(os.environ, SPENDGUARD_HOME=home, SPENDGUARD_SURFACE_TEST_CHILD="1")
        raise SystemExit(subprocess.call([sys.executable, *sys.argv], env=env))

from spendguard.interface.capability_cli_callable_generation import registered_callable_cli_commands  # noqa: E402
from spendguard.interface.capability_surface_generation import capture_capability_tool_call  # noqa: E402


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
            yield 'two', None, {'error': 'failed'}
        with patch('os.fdopen', side_effect=observe_staging_file), \
                patch('spendguard.generate.execution.embeddings.collect_embed_batch', return_value=rows()):
            result = capture_capability_tool_call(variant, {
                'batch_id': 'batch', 'output_path': str(destination), 'intent': 'test',
            })
        assert result == {'output_path': str(destination), 'rows': 2}
        content = [json.loads(line) for line in destination.read_text().splitlines()]
        assert content == [
            {'custom_id': 'one', 'vector': [0.25], 'info': {'usage': {'input_tokens': 1}}},
            {'custom_id': 'two', 'vector': None, 'info': {'error': 'failed'}},
        ]


def verify_duplicate_override_reaches_all_submission_surfaces():
    """The explicit override reaches the guarded chokepoint via API, CLI, and MCP."""
    from spendguard.generate.execution import embeddings, openai_batch_cli, submit
    from spendguard.interface.capability_registry import CAPABILITIES
    from spendguard.interface.capability_surface_generation import capture_capability_tool_call

    capability = next(item for item in CAPABILITIES if item.semantic_id == 'api_contract_7')
    variant = next(item for item in capability.variants if item.reference.endswith(':embed_batch'))
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-override-') as directory:
        request = str(Path(directory) / 'input.jsonl')
        with patch('spendguard.manage.admission.admission_accessors.resolve__provider_of', return_value='openai'), \
                patch.object(submit, 'guarded_submit', return_value='accepted') as guarded:
            result = embeddings.embed_batch(['input'], model='openai:test', jsonl_path=request,
                                            allow_duplicate_submission=True)
            assert result['batch_id'] == 'accepted'
            assert guarded.call_args.kwargs['allow_duplicate_submission'] is True
            guarded.reset_mock()
            result = capture_capability_tool_call(variant, {'texts': ['input'], 'model': 'openai:test',
                'jsonl_path': request, 'allow_duplicate_submission': True})
            assert result['batch_id'] == 'accepted'
            assert guarded.call_args.kwargs['allow_duplicate_submission'] is True
        with patch('spendguard.submit.guarded_submit', return_value='accepted') as guarded:
            assert openai_batch_cli.submit_batch_jsonl(['--jsonl', request, '--model', 'test',
                                                       '--allow-duplicate-submission']) == 0
            assert guarded.call_args.kwargs['allow_duplicate_submission'] is True


if __name__ == '__main__':
    verify_embed_batch_file_surface_streaming()
    verify_duplicate_override_reaches_all_submission_surfaces()
    print('Embedding batch file surface streams rows and reports count')
