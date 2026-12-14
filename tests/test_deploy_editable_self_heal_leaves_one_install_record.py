"""Deploy self-healing must leave one discoverable editable installation."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-deploy-editable-self-heal-leaves-one-install-record-")
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from spendguard import gate
from spendguard.interface import cli
from test_distribution_apply_spares_development_checkout import guard_distribution_running_interpreter_site

EDITABLE_TOY_DISTRIBUTION = 'spendguard-editable-heal-fixture'
EDITABLE_TOY_MODULE = 'spendguard_editable_heal_fixture'
EDITABLE_TOY_VERSIONS = ('1.0.0', '1.0.1', '1.0.2')
EDITABLE_SETUP_REQUIREMENT = 'setuptools>=64'
EDITABLE_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
EDITABLE_WHEELHOUSE = EDITABLE_REPOSITORY_ROOT / 'src' / 'spendguard' / 'platform' / 'distribution_build_wheels'
EDITABLE_DOUBLING_INSTALL_ARGUMENTS = ('-m', 'pip', 'install', '--no-cache-dir', '-e')


def editable_heal_command(*arguments, env, cwd=None):
    return subprocess.run([str(argument) for argument in arguments], env=env, cwd=cwd,
                          capture_output=True, text=True, check=True)


def editable_heal_write_version(package, version):
    (package / '__init__.py').write_text(f'__version__ = {version!r}\n')


def editable_heal_metadata(python, environment):
    code = (
        'import importlib.metadata as m, json, sys\n'
        'name = sys.argv[1]\n'
        'records = [d.version for d in m.distributions() if d.metadata.get("Name", "").lower() == name.lower()]\n'
        'print(json.dumps({"version": m.version(name), "records": records}))\n'
    )
    import json
    return json.loads(editable_heal_command(python, '-c', code, EDITABLE_TOY_DISTRIBUTION,
                                            env=environment).stdout)


def exercise_editable_heal_single_record(already_doubled):
    with guard_distribution_running_interpreter_site(), tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        home = root / 'home'
        home.mkdir()
        temporary_directory = root / 'tmp'
        temporary_directory.mkdir()
        toy = root / 'toy'
        package = toy / 'src' / EDITABLE_TOY_MODULE
        package.mkdir(parents=True)
        (toy / 'pyproject.toml').write_text(
            '[build-system]\n'
            f'requires = [{EDITABLE_SETUP_REQUIREMENT!r}]\n'
            'build-backend = "setuptools.build_meta"\n'
            '[project]\n'
            f'name = {EDITABLE_TOY_DISTRIBUTION!r}\n'
            'dynamic = ["version"]\n'
            '[tool.setuptools.dynamic]\n'
            f'version = {{attr = "{EDITABLE_TOY_MODULE}.__version__"}}\n'
            '[tool.setuptools.packages.find]\n'
            'where = ["src"]\n')
        environment = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(home),
                           TMPDIR=str(temporary_directory), PYTHONNOUSERSITE='1', GATE_DISABLE='1',
                           PIP_NO_INDEX='1', PIP_FIND_LINKS=str(EDITABLE_WHEELHOUSE))
        environment.pop('PYTHONPATH', None)
        venv = root / 'venv'
        editable_heal_command(sys.executable, '-m', 'venv', venv, env=environment)
        python = venv / 'bin' / 'python'
        editable_heal_command(python, '-m', 'pip', 'install', '--no-index', '--find-links',
                              EDITABLE_WHEELHOUSE, EDITABLE_SETUP_REQUIREMENT, env=environment)
        editable_heal_write_version(package, EDITABLE_TOY_VERSIONS[0])
        editable_heal_command(python, '-m', 'pip', 'install', '--no-index', '--no-deps',
                              '--no-build-isolation', '-e', toy, env=environment)
        trigger_environment = dict(environment, PYTHONPATH=str(toy / 'src'))
        target_index = 1
        if already_doubled:
            editable_heal_write_version(package, EDITABLE_TOY_VERSIONS[1])
            editable_heal_command(python, *EDITABLE_DOUBLING_INSTALL_ARGUMENTS, toy,
                                  env=trigger_environment)
            target_index = 2
        site = next((venv / 'lib').glob('python*/site-packages'))
        normalized = EDITABLE_TOY_DISTRIBUTION.replace('-', '_')
        if already_doubled:
            assert len(list(site.glob(f'{normalized}-*.dist-info'))) == 2
            assert len(list(site.glob(f'__editable__.{normalized}-*.pth'))) == 2
        expected = EDITABLE_TOY_VERSIONS[target_index]
        editable_heal_write_version(package, expected)

        def editable_heal_stale_probe():
            installed = editable_heal_metadata(python, environment)['version']
            return installed != expected, expected, installed

        with patch.dict(os.environ, trigger_environment, clear=True), \
             patch.object(cli.sys, 'executable', str(python)), \
             patch.object(gate, '_stale_editable_install', side_effect=editable_heal_stale_probe):
            success, failure = cli._deploy_align_active_editable_install(toy)
        assert success, failure
        infos = list(site.glob(f'{normalized}-*.dist-info'))
        pths = list(site.glob(f'__editable__.{normalized}-*.pth'))
        assert len(infos) == 1, f'expected one dist-info, found {infos}'
        assert len(pths) == 1, f'expected one editable pth, found {pths}'
        assert infos[0].name == f'{normalized}-{expected}.dist-info', infos
        assert pths[0].name == f'__editable__.{normalized}-{expected}.pth', pths
        metadata = editable_heal_metadata(python, environment)
        assert metadata['version'] == expected, metadata
        assert metadata['records'] == [expected], metadata


def test_deploy_editable_heal_replaces_old_record():
    exercise_editable_heal_single_record(False)


def test_deploy_editable_heal_repairs_existing_duplicates():
    exercise_editable_heal_single_record(True)


if __name__ == '__main__':
    test_deploy_editable_heal_replaces_old_record()
    test_deploy_editable_heal_repairs_existing_duplicates()
