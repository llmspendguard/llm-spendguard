"""A bounded deep walk still includes deploy's shallow consumer inventory."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-shallow-inventory-")
import tempfile
import os
import subprocess
from pathlib import Path
from unittest.mock import patch
import venv as python_venv

from spendguard.platform import setup


def test_distribution_discovers_shallow_consumer_before_budget_exhaustion():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / 'aaa' / 'nested').mkdir(parents=True)
        repository = root / 'project'
        repository.mkdir()
        (repository / '.git').touch()
        venv = repository / '.venv'
        python_venv.EnvBuilder(with_pip=False, symlinks=True).create(venv)
        interpreter = venv / 'bin' / 'python'
        environment = dict(os.environ, PYTHONPATH=str(Path(setup.__file__).resolve().parents[2]),
                           SPENDGUARD_HOME=str(root / 'probe-home'))
        subprocess.run([str(interpreter), '-c', 'import spendguard'], env=environment, check=True)
        settings = {'workspace_roots': [root], 'workspace_extra_venv_dirs': [],
                    'workspace_scan_depth': 2, 'distribution_scan_directory_budget': 1}
        with patch.object(setup._platform_accessors, 'resolve_registered_interpreters', return_value=[]), \
             patch.object(setup._platform_accessors, 'resolve_discover_host_spendguard_installations',
                          return_value={'installations': [], 'gaps': []}):
            result = setup.discover_distribution_interpreters(settings=settings)
        assert str(venv.resolve() / 'bin' / 'python') in {row['python'] for row in result['interpreters']}
        assert any('budget exhausted' in gap['reason'] for gap in result['gaps'])


if __name__ == '__main__':
    test_distribution_discovers_shallow_consumer_before_budget_exhaustion()
    print('OK test_distribution_shallow_inventory: 1 test passed')
