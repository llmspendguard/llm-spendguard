"""Runtime resource locations must exist in both the checkout and a built wheel."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-packaged-resource-resolution-")
from importlib.resources import files
from pathlib import Path
import subprocess
import shutil
import tempfile
import venv
from zipfile import ZipFile

import spendguard
from spendguard.analyze.assurance import capability_readiness, ledger_performance_benchmark
from spendguard.analyze.spend_reporting import receipt_cli
from spendguard import domain_legacy_path_shim
from spendguard.interface import capability_cli_projection_models, capability_registry
from spendguard.platform import offline_python_build
from spendguard.platform.distribution import DISTRIBUTION_WHEEL_BUILD_COMMAND, ignore_distribution_checkout_build_artifacts
from spendguard.store.reference_data import model_catalog
from spendguard.analyze.treasury import subscription_headroom_surfaces

RESOURCE_ROOT = Path(spendguard.__file__).parent
REPOSITORY_ROOT = RESOURCE_ROOT.parent.parent
RESOURCE_LOOKUPS = (
    (files(capability_readiness.__package__.partition('.')[0]), capability_readiness.READINESS_MANIFEST_RESOURCE),
    (files(ledger_performance_benchmark.__package__), ledger_performance_benchmark.LEDGER_PERFORMANCE_BASELINE_RESOURCE),
    (files(subscription_headroom_surfaces.__package__.partition('.')[0]), subscription_headroom_surfaces.SURFACE_CONFIG_RESOURCE),
    *((files(spendguard), getattr(capability_cli_projection_models, name)) for name in (
        'CAPABILITY_CLI_DISPATCH_RESOURCE', 'CAPABILITY_CLI_ARGUMENT_RESOURCE',
        'CAPABILITY_CLI_MANUAL_RESOURCE', 'CAPABILITY_CLI_GRAMMAR_RESOURCE')),
    *((files(capability_registry.__package__), getattr(capability_registry, name)) for name in (
        'CAPABILITY_MCP_CONTRACT_RESOURCE', 'CAPABILITY_REGISTRY_RESOURCE')),
    (Path(receipt_cli.__file__).parent, receipt_cli.STOP_RECEIPT_RENDERER_NAME),
    (Path(domain_legacy_path_shim.__file__).parent, domain_legacy_path_shim.DOMAIN_CONTEXT_REGISTRY_FILENAME),
    (Path(offline_python_build.__file__).parent, offline_python_build.PYTHON_BUILD_WHEELHOUSE_DIRECTORY),
    *((Path(model_catalog._HERE), getattr(model_catalog, name)) for name in (
        '_CATALOG_JSON_FILENAME', '_CATALOG_SEED_FILENAME', '_CATALOG_SCHEMA_FILENAME')),
)


def verify_packaged_resource_resolution():
    resources = [Path(str(parent.joinpath(name))) for parent, name in RESOURCE_LOOKUPS]
    for resource in resources:
        assert resource.exists(), f'missing checkout resource: {resource}'
    with tempfile.TemporaryDirectory() as directory:
        checkout = Path(directory) / 'checkout'
        shutil.copytree(REPOSITORY_ROOT, checkout, ignore=ignore_distribution_checkout_build_artifacts)
        builder = Path(directory) / 'builder'
        builder_environment = venv.EnvBuilder(with_pip=True, system_site_packages=True)
        builder_python = builder_environment.ensure_directories(builder).env_exe
        builder_environment.create(builder)
        offline_python_build.ensure_python_build_backend(checkout, builder_python)
        subprocess.run([str(builder_python), *DISTRIBUTION_WHEEL_BUILD_COMMAND,
                        '--wheel-dir', directory, str(checkout)], check=True, stdout=subprocess.DEVNULL)
        wheel, = Path(directory).glob('*.whl')
        with ZipFile(wheel) as archive:
            members = set(archive.namelist())
        for resource in resources:
            relative = resource.relative_to(RESOURCE_ROOT.parent).as_posix()
            assert relative in members or (resource.is_dir() and any(
                member.startswith(relative + '/') for member in members)), f'missing wheel resource: {relative}'
    print(f'packaged resource resolution pass: {len(resources)} lookups')


if __name__ == '__main__':
    verify_packaged_resource_resolution()
