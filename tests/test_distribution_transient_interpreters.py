"""Excluded interpreter paths retain hooks and report failed probes."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-transient-dist-")

import tempfile
import sys
from pathlib import Path
from unittest.mock import patch

from spendguard.platform import distribution, setup


def test_distribution_transient_venv_keeps_hooks_and_reports_unreviewed_probe():
    with tempfile.TemporaryDirectory() as directory:
        venv = Path(directory) / "venv"
        site = venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        site.mkdir(parents=True)
        owned = site / setup._PTH_NAME
        owned.write_text(setup._PTH_SENTINEL)
        original_hook = owned.read_bytes()
        foreign = site / setup._SITECUSTOMIZE_HOOK_NAME
        foreign.write_text("unrelated hook")
        python = str(venv / "bin" / "python")
        item = {"kind": "venv", "venv": str(venv)}
        with patch.object(distribution.fleet, "interpreter_registration_refusal", return_value="temporary_root", create=True), \
                patch.object(distribution, "inspect_distribution_install", side_effect=AssertionError("probed")), \
                patch.object(distribution, "probe_distribution_interpreter", return_value={
                    "confirmed": False, "error": "synthetic interpreter unavailable"}) as probe, \
                patch.object(distribution.setup, "_interpreter_purelib", side_effect=AssertionError("probed")):
            planned = distribution.plan_distribution_interpreter_sources({python: item}, {}, {})
            rows = []
            distribution.append_distribution_interpreter_rows(
                planned, False, False, None, {}, {}, {}, None, None, {}, {}, rows)
        assert rows[0]["kind"] == "temporary_root"
        assert owned.read_bytes() == original_hook
        assert foreign.read_text() == "unrelated hook"
        assert rows[0]["probe"]["confirmed"] is False
        assert not rows[0]["on_version"] and not rows[0]["healthy"]
        assert "UNREVIEWED" in rows[0]["straggler_reason"]
        probe.assert_called_once_with(python, {})


if __name__ == "__main__":
    test_distribution_transient_venv_keeps_hooks_and_reports_unreviewed_probe()
