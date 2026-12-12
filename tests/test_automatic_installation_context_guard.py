"""Automatic installers refuse a foreign home before touching consumers."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-automatic-installation-context-guard-")
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
from spendguard import config, consumer_audit  # noqa: E402
from spendguard.platform import distribution, host_scheduler_boundary  # noqa: E402


def prove_automatic_installation_context_refusal():
    with tempfile.TemporaryDirectory() as temporary:
        foreign_home = Path(temporary) / Path(config.DEFAULT_SPENDGUARD_HOME).name
        facts = {"sdk": (), "spendguard_import": False, "source_text_mentions": (), "completeness_flag": ""}
        with patch.object(config, "HOME", foreign_home), \
                patch.object(config, "DEFAULT_SPENDGUARD_HOME", foreign_home), patch.dict(os.environ, {"HOME": temporary, "SPENDGUARD_HOME": str(foreign_home)}):
            assert not host_scheduler_boundary.canonical_spendguard_home()
            with patch.object(consumer_audit, "probe_consumer_interpreter", return_value={}), \
                    patch.object(consumer_audit, "_live_pids", return_value=[]), \
                    patch.object(consumer_audit, "_consumer_verdict", return_value=consumer_audit.CONSUMER_AUDIT_NOT_ENFORCING), \
                    patch("spendguard.platform.platform_accessors.resolve_install_hook") as install:
                try:
                    consumer_audit._audit_consumer_venv(None, Path(temporary), facts, True, None, True, False)
                except host_scheduler_boundary.HostSchedulerMutationRefused as exc:
                    assert "non-canonical" in str(exc)
                else:
                    raise AssertionError("consumer auto-arm accepted foreign home")
                install.assert_not_called()
            with patch.object(distribution, "review_distribution_pending_restores") as review:
                try:
                    distribution.distribute_fleet()
                except host_scheduler_boundary.HostSchedulerMutationRefused as exc:
                    assert "non-canonical" in str(exc)
                else:
                    raise AssertionError("distribution accepted foreign home")
                review.assert_not_called()
    with patch.object(host_scheduler_boundary, "canonical_spendguard_home", return_value=True), \
            patch.object(host_scheduler_boundary.subprocess, "run") as probe:
        probe.return_value.stdout = temporary
        try:
            host_scheduler_boundary.require_host_installation_consistency(sys.executable)
        except host_scheduler_boundary.HostSchedulerMutationRefused as exc:
            assert "source tree differs" in str(exc)
        else:
            raise AssertionError("foreign interpreter source accepted")
    print("PASS automatic installation context refusal")


if __name__ == "__main__":
    prove_automatic_installation_context_refusal()
