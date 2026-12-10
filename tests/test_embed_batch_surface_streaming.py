"""The generated file surfaces consume embedding rows once without materializing them."""
import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from spendguard.interface.capability_cli_callable_generation import registered_callable_cli_commands
from spendguard.interface.capability_surface_generation import capture_capability_tool_call


def verify_embed_batch_file_surface_streaming():
    """The registered writer produces each row and reports its path and count."""
    _, variant = registered_callable_cli_commands()['collect-embed-batch']
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-surface-') as directory:
        destination = Path(directory) / 'vectors.jsonl'
        with destination.open('x', encoding='utf-8') as output:
            observed_output = MagicMock(wraps=output)
            observed_output.__enter__.return_value = observed_output
            def rows():
                yield 'one', [0.25], {'usage': {'input_tokens': 1}}
                assert observed_output.write.call_count == 1
                yield 'two', None, {'error': 'failed'}
            with patch('spendguard.interface.capability_cli_dispatch_generation.open', return_value=observed_output), \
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


if __name__ == '__main__':
    verify_embed_batch_file_surface_streaming()
    print('Embedding batch file surface streams rows and reports count')
