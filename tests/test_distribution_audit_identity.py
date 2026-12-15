"""Audit interpreters retain their filesystem identity and structural kind."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-audit-identity-")
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
from spendguard.platform import distribution


def exercise_distribution_audit_interpreter_identity():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        base = root / "base" / "bin" / "python"
        base.parent.mkdir(parents=True)
        base.touch()
        alias = base.with_name("python-alias")
        alias.symlink_to(base)
        managed = root / "managed" / "bin" / "python"
        managed.parent.mkdir(parents=True)
        managed.touch()
        venv = root / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").touch()
        (venv / "bin" / "python").symlink_to(base)
        audit = {"consumers": [{"python": str(alias)}, {"python": str(managed)},
                               {"python": str(venv / "bin" / "python")}], "pruned_at_depth": []}
        inventory = {"interpreters": [{"python": str(base), "venv": None, "kind": "framework-python"}], "gaps": []}
        captured = []
        with patch.object(distribution, "review_distribution_pending_restores", return_value=[]), \
             patch.object(distribution, "resolve_distribution_target", return_value={"sha": "fixture", "version": "fixture"}), \
             patch.object(distribution, "distribution_policy", return_value={"probe_timeout_s": 1}), \
             patch.object(distribution.consumer_audit, "audit_consumer_workspaces", return_value=audit), \
             patch.object(distribution, "discover_distribution_inventory", return_value=(inventory, None)), \
             patch.object(distribution, "inspect_distribution_install", return_value={}), \
             patch.object(distribution, "distribution_dev_venv_status", return_value=(False, None)), \
             patch.object(distribution.distribution_user_site, "probe_distribution_user_site", return_value={"site": str(root)}), \
             patch.object(distribution.distribution_user_site, "recorded_distribution_user_artifacts", return_value=[]), \
             patch.object(distribution, "append_distribution_interpreter_rows", side_effect=lambda planned, *args: captured.extend(planned)), \
             patch.object(distribution, "attest_distribution_host", return_value=distribution.distribution_surface_row("host", "host", True, True)), \
             patch.object(distribution, "attest_distribution_api_consumers", return_value=[]), \
             patch.object(distribution, "attest_distribution_daemons", return_value=[]):
            distribution.distribute_fleet(check=True, settings={})
        rows = {python: item for python, item, *_ in captured}
        assert set(rows) == {str(base), str(managed), str(venv / "bin" / "python")}, rows
        assert rows[str(managed)]["kind"] == "framework-python", rows
        assert rows[str(venv / "bin" / "python")]["kind"] == "venv", rows


exercise_distribution_audit_interpreter_identity()
print("OK audit identity and structural classification")
