"""The deploy gate runs in the checkout being promoted, regardless of caller cwd."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-deploy-gate-child-working-directory-')
import contextlib
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

os.environ["SPENDGUARD_LAUNCHAGENTS_DIR"] = tempfile.mkdtemp(prefix="spendguard-deploy-gate-launchagents-")

from spendguard import cli, config, release

DEPLOY_GATE_TEST_CHECKOUT = Path(__file__).resolve().parents[1]
recorded_gate_launches = []


def record_deploy_gate_launch(command, **kwargs):
    recorded_gate_launches.append((command, kwargs))
    return SimpleNamespace(returncode=1)


with tempfile.TemporaryDirectory() as foreign_directory:
    original_directory = Path.cwd()
    try:
        os.chdir(foreign_directory)
        with patch.object(release, "_tracked_dirty", return_value=False), \
             patch.object(config, "single_instance_lock", return_value=contextlib.nullcontext(True)), \
             patch.object(cli, "_deploy_align_active_editable_install", return_value=(True, "")), \
             patch.object(cli, "_deploy_execute_subprocess", side_effect=record_deploy_gate_launch):
            cli.cli_core_deploy([], "deploy", [])
    finally:
        os.chdir(original_directory)

assert len(recorded_gate_launches) == 1
assert Path(recorded_gate_launches[0][1].get("cwd", foreign_directory)).resolve() == DEPLOY_GATE_TEST_CHECKOUT, "deploy gate cwd must be the promoted repo root"
