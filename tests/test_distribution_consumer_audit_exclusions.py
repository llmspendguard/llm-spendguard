"""Distribution exclusions apply before the consumer audit probes an interpreter."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-consumer-audit-exclusions-")
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.analyze.assurance import consumer_audit
from spendguard.platform import distribution


def test_consumer_audit_skips_disallowed_interpreters_before_probe():
    with TemporaryDirectory() as scratch:
        repository = Path(scratch) / "repository"
        venv = repository / "environment"
        venv.mkdir(parents=True)
        settings = {"workspace_roots": [repository], "workspace_extra_venv_dirs": [],
                    "consumer_audit_exempt": [], "workspace_scan_depth": 1}
        facts = {"sdk": (), "spendguard_import": False, "source_text_mentions": (), "completeness_flag": None}
        with patch.object(consumer_audit, "enumerate_consumer_repositories",
                          return_value={"repositories": [repository], "pruned_at_depth": []}), \
             patch.object(consumer_audit, "repository_import_facts", return_value=facts), \
             patch.object(consumer_audit, "enumerate_consumer_venvs", return_value=[venv]), \
             patch.object(consumer_audit, "probe_consumer_interpreter", side_effect=AssertionError("probed")):
            result = consumer_audit.audit_consumer_workspaces("revision", auto_arm=False, settings=settings,
                                                             inspect_allowed=lambda _venv: False)
        assert result["consumers"] == []


def test_distribution_consumer_inspection_applies_structural_refusals():
    with TemporaryDirectory() as scratch:
        venv = Path(scratch) / "environment"
        venv.mkdir()
        assert not distribution.distribution_consumer_inspection_allowed(venv, [])
        with patch.object(distribution.fleet, "interpreter_registration_refusal", return_value=None), \
             patch.object(distribution.distribution_service_targets, "classify_versioned_service_target",
                          return_value=("superseded_service_venv", "declaration")):
            assert not distribution.distribution_consumer_inspection_allowed(venv, [])
        with patch.object(distribution.fleet, "interpreter_registration_refusal", return_value=None), \
             patch.object(distribution.distribution_service_targets, "classify_versioned_service_target",
                          return_value=(None, None)):
            assert distribution.distribution_consumer_inspection_allowed(venv, [])
        (venv / distribution.setup.HOOK_FREE_VENV_MARKER).touch()
        assert not distribution.distribution_consumer_inspection_allowed(venv, [])


if __name__ == "__main__":
    test_consumer_audit_skips_disallowed_interpreters_before_probe()
    test_distribution_consumer_inspection_applies_structural_refusals()
