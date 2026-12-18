"""Distribution runtime dependency cases."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-runtime-dependency-")
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from test_distribution_apply_spares_development_checkout import apply_fixture_command
import _distribution_runtime_dependency_fixture as distribution_fixture
from _distribution_runtime_dependency_fixture import (
    DISTRIBUTION_PIN_OLD_VERSION, DISTRIBUTION_PIN_PACKAGE,
    DISTRIBUTION_PROOF_PACKAGE_GLOB, DISTRIBUTION_PROOF_PYTHON_PATH,
    distribution_pin_project, distribution_pin_run,
    distribution_proof_copy_interpreter,
)


def test_distribution_proof_template_copy_isolation():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        old = root / 'old'
        distribution_pin_project(old, DISTRIBUTION_PIN_PACKAGE, DISTRIBUTION_PIN_OLD_VERSION, 'spendguard')
        environment = dict(os.environ, PYTHONNOUSERSITE='1', GATE_DISABLE='1', PIP_NO_INDEX='1')
        environment.pop('PYTHONPATH', None)
        first, second = root / 'first', root / 'second'
        distribution_proof_copy_interpreter(first, environment, old, [], set())
        with patch.object(distribution_fixture, 'apply_fixture_command', wraps=apply_fixture_command) as commands:
            distribution_proof_copy_interpreter(second, environment, old, [], set())
            assert not commands.called, 'reusing a state must not build or install again'
        for consumer in (first, second):
            result = apply_fixture_command(consumer / DISTRIBUTION_PROOF_PYTHON_PATH, '-c',
                'import spendguard, sys; print(spendguard.__version__); print(sys.prefix)', env=environment)
            assert result.stdout.splitlines() == [DISTRIBUTION_PIN_OLD_VERSION, str(consumer)]
        first_package = next(first.glob(DISTRIBUTION_PROOF_PACKAGE_GLOB))
        second_package = next(second.glob(DISTRIBUTION_PROOF_PACKAGE_GLOB))
        original = second_package.read_bytes()
        first_package.write_text('mutated')
        assert second_package.read_bytes() == original



def test_distribution_refuses_missing_runtime_dependency_before_mutation():
    distribution_pin_run(False)



def test_distribution_installs_available_runtime_dependency():
    distribution_pin_run(True)



if __name__ == '__main__':
    test_distribution_proof_template_copy_isolation()
    test_distribution_refuses_missing_runtime_dependency_before_mutation()
    test_distribution_installs_available_runtime_dependency()
