"""The generated file surfaces consume embedding rows once without materializing them."""
import json
import os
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


if __name__ == '__main__':
    verify_embed_batch_file_surface_streaming()
    print('Embedding batch file surface streams rows and reports count')
