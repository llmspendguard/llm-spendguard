"""Installer migration and doctor notice regression checks."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from spendguard.analyze.spend_reporting import receipt_cli
from spendguard.manage.admission import admission_accessors

PROBE_COUNT = 5
LEGACY_COMMAND = "spendguard receipt --stop-hook"
UNRELATED_COMMAND = "other-hook"


def test_stop_receipt_install_migrates_and_probe():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        settings = home / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": LEGACY_COMMAND},
            {"type": "command", "command": UNRELATED_COMMAND}]}]}}))
        with patch.object(Path, "home", return_value=home), \
             patch.object(receipt_cli.config, "HOME", home / "spendguard"), \
             patch.object(receipt_cli, "_spendguard_bin", return_value=str(Path(sys.executable).with_name("spendguard"))), \
             patch.object(admission_accessors, "resolve_install_residency_gate", lambda **kwargs: None):
            assert "install-receipts" in receipt_cli.stop_receipt_upgrade_notice()
            receipt_cli._install_claude_code()
            receipt_cli._install_claude_code()
            assert receipt_cli.stop_receipt_upgrade_notice() is None
            config = json.loads(settings.read_text())
            hooks = [hook["command"] for group in config["hooks"]["Stop"] for hook in group["hooks"]]
            assert UNRELATED_COMMAND in hooks and LEGACY_COMMAND not in hooks
            assert sum("stop_receipt_renderer.py" in command for command in hooks) == 1
            probe = Path(__file__).resolve().parents[1] / "scripts/probe/probe_installed_stop_receipt.py"
            result = subprocess.run([sys.executable, str(probe), str(PROBE_COUNT), "--settings", str(settings)],
                                    text=True, capture_output=True, check=True,
                                    env={**os.environ, "SPENDGUARD_HOME": str(home / "spendguard")})
            assert all(label in result.stdout for label in ("p50=", "p90=", "max="))
            print(result.stdout.strip())
            receipt_cli._install_claude_code(remove=True)
            remaining = json.loads(settings.read_text())["hooks"]["Stop"]
            assert [hook["command"] for group in remaining for hook in group["hooks"]] == [UNRELATED_COMMAND]


if __name__ == "__main__":
    test_stop_receipt_install_migrates_and_probe()
    print("stop receipt migration: 1 check passed")
