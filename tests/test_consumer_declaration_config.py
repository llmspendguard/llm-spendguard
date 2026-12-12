"""Operator declarations remain explicit, reasoned, and path-specific."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-consumer-declaration-config-")
import os
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from spendguard import config, setup


def test_consumer_declaration_config():
    with TemporaryDirectory() as directory:
        repository = Path(directory).resolve()
        environment = repository / 'environment'
        declarations = [
            {'path': str(repository), 'status': 'exempt', 'reason': 'operator assessment'},
            {'path': str(environment), 'status': 'governed', 'reason': 'deployment requires coverage'},
        ]
        config.save_config(lambda data: data.update(consumer_audit_declarations=declarations))
        assert config.consumer_declaration_for(environment, repository) == declarations[1]
        assert config.consumer_declaration_for(repository / 'other', repository) == declarations[0]
        assert config.consumer_declaration_for(repository.parent / 'unrelated') is None
        declarations[1]['reason'] = ''
        assert setup.cmd_config(['set', 'consumers.audit_declarations', json.dumps(declarations)]) != 0
        assert config.consumer_declaration_for(environment, repository)['reason'] == 'deployment requires coverage'
        config.save_config(lambda data: data.update(consumer_audit_declarations=declarations))
        try:
            config.consumer_declaration_for(environment, repository)
        except ValueError as error:
            assert 'reason' in str(error)
        else:
            raise AssertionError('declaration without reason accepted')


if __name__ == '__main__':
    assert os.environ.get('SPENDGUARD_HOME'), 'set an isolated SPENDGUARD_HOME before startup'
    test_consumer_declaration_config()
    print('PASS: consumer declaration configuration')
