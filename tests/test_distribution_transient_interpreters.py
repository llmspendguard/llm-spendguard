"""Excluded interpreter paths are never executed and only owned hooks are removed."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-transient-dist-")

import tempfile
import sys
from pathlib import Path
from unittest.mock import patch

from spendguard.platform import distribution, setup


def test_distribution_transient_venv_is_not_probed():
    with tempfile.TemporaryDirectory() as directory:
        venv = Path(directory) / "venv"
        site = venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        site.mkdir(parents=True)
        owned = site / setup._PTH_NAME
        owned.write_text(setup._PTH_SENTINEL)
        foreign = site / setup._SITECUSTOMIZE_HOOK_NAME
        foreign.write_text("unrelated hook")
        python = str(venv / "bin" / "python")
        item = {"kind": "venv", "venv": str(venv)}
        with patch.object(distribution.fleet, "interpreter_registration_refusal", return_value="linked_worktree", create=True), \
                patch.object(distribution, "inspect_distribution_install", side_effect=AssertionError("probed")), \
                patch.object(distribution, "probe_distribution_interpreter", side_effect=AssertionError("probed")), \
                patch.object(distribution.setup, "_interpreter_purelib", side_effect=AssertionError("probed")):
            planned = distribution.plan_distribution_interpreter_sources({python: item}, {}, {})
            rows = []
            distribution.append_distribution_interpreter_rows(
                planned, False, False, None, {}, {}, {}, None, None, {}, {}, rows)
        assert rows[0]["kind"] == "linked_worktree"
        assert not owned.exists()
        assert foreign.read_text() == "unrelated hook"


if __name__ == "__main__":
    test_distribution_transient_venv_is_not_probed()
