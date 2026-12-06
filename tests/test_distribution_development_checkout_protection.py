"""Development source identity must protect a sibling worktree."""
import tempfile
from unittest.mock import patch
from pathlib import Path

from spendguard.platform import distribution


def exercise_sibling_editable_checkout_protection():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        main = root / "main"
        sibling = root / "sibling"
        common = main / ".git"
        linked = common / "worktrees" / "sibling"
        linked.mkdir(parents=True)
        sibling.mkdir()
        (sibling / ".git").write_text(f"gitdir: {linked}\n")
        install = {"install_kind": "editable", "editable_origin": str(sibling)}
        status, error = distribution.distribution_dev_venv_status(install, {"checkout": str(main)}, sibling / "venv")
        assert (status, error) == ("development_checkout", None), (status, error)


exercise_sibling_editable_checkout_protection()
print("OK sibling editable checkout protected")


def exercise_disagreeing_editable_provenance():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        venv = root / "venv"
        site = venv / "lib" / "python" / "site-packages"
        site.mkdir(parents=True)
        marker = site / "__editable__.llm_spendguard-test.pth"
        source = root / "source"
        marker.write_text(str(root / "other" / "src") + "\n")
        record = {"install_kind": "editable", "editable_origin": str(source)}
        with patch("spendguard.platform.manifest.inspect_interpreter_install_kind", return_value=record), \
             patch.object(distribution.setup, "interpreter_gate_hook_prefers_installed", return_value=False):
            inspected = distribution.inspect_distribution_install(venv / "bin" / "python", {})
        status, reason = distribution.distribution_dev_venv_status(inspected, {"checkout": str(source)}, venv)
        assert status is None and reason == "editable_pth_direct_url_disagree", (status, reason)
        old_record = {key: value for key, value in inspected.items() if key != "editable_provenance_error"}
        old_status, old_reason = distribution.distribution_dev_venv_status(old_record, {"checkout": str(source)}, venv)
        assert (old_status, old_reason) != (status, reason), "old provenance behavior survived"


exercise_disagreeing_editable_provenance()
print("OK conflicting editable provenance is named")
