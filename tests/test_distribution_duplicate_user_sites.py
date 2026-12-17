"""Framework aliases sharing a user site select one install target."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-duplicate-user-sites-")
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock

from spendguard.platform import distribution


def test_distribution_reports_shared_user_site_once():
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        site = root / "site"
        site.mkdir()
        first, second = (str(root / name) for name in ("python-a", "python-b"))
        target = {"sha": "fixture", "version": "fixture", "green_version": "fixture", "checkout": str(root)}
        inventory = {"interpreters": [{"python": p, "kind": "framework-python"} for p in (first, second)], "gaps": []}
        audit = {"consumers": [], "pruned_at_depth": []}
        with patch.object(distribution, "resolve_distribution_target", return_value=target), \
             patch.object(distribution, "distribution_policy", return_value={"probe_timeout_s": 5, "install_timeout_s": 5}), \
             patch.object(distribution.consumer_audit, "audit_consumer_workspaces", return_value=audit), \
             patch.object(distribution.setup, "discover_distribution_interpreters", return_value=inventory), \
             patch.object(distribution.fleet, "interpreter_registration_refusal", return_value=None, create=True), \
             patch.object(distribution, "inspect_distribution_install", return_value={}), \
             patch.object(distribution, "probe_distribution_interpreter", return_value={"confirmed": True, "gate_enforcing": True}), \
             patch.object(distribution, "distribution_framework_on_target", return_value=(True, None)), \
             patch.object(distribution, "attest_distribution_host", return_value=distribution.distribution_surface_row("host", "host")), \
             patch.multiple(distribution, attest_distribution_api_consumers=Mock(return_value=[]), attest_distribution_daemons=Mock(return_value=[])), \
             patch.object(distribution.distribution_user_site, "probe_distribution_user_site", return_value={"site": str(site)}), \
             patch.object(distribution.distribution_user_site, "recorded_distribution_user_artifacts", return_value=[]):
            result = distribution.distribute_fleet(dry_run=True, settings={})
        rows = {row["surface"]: row for row in result["surfaces"]}
        assert rows[first]["action_taken"] == "would-arm-user-hook-no-pip"
        assert rows[second]["kind"] == "duplicate_user_site", rows[second]
        assert rows[second]["duplicate_of"] == first


def test_distribution_duplicate_user_site_selection():
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        first, alias, other = (str(root / name) for name in ("python-a", "python-b", "python-c"))
        site = root / "site"
        site.mkdir()
        site_alias = root / "site-alias"
        site_alias.symlink_to(site, target_is_directory=True)
        other_site = root / "other-site"
        other_site.mkdir()
        item = {"kind": "framework-python", "venv": None}
        planned = [(name, dict(item), {}, False, None) for name in (first, alias, other)]
        sites = {first: {"site": str(site)}, alias: {"site": str(site_alias)},
                 other: {"site": str(other_site)}}
        result = distribution.deduplicate_distribution_user_site_targets(planned, sites)
        wheels, editables = distribution.select_distribution_install_candidates(result)
        assert [entry[0] for entry in wheels] == [first, other]
        assert not editables
        assert result[1][3] == "duplicate_user_site"
        assert result[1][1]["duplicate_of"] == first
        with patch.object(distribution, "probe_distribution_interpreter", return_value={"confirmed": True, "gate_enforcing": True}), \
             patch.object(distribution, "distribution_framework_on_target", return_value=(True, None)):
            rows = []
            distribution.append_distribution_interpreter_rows(result, True, False, None, {}, sites, {}, None, None, {}, {}, rows)
        assert rows[1]["kind"] == "duplicate_user_site"
        assert rows[1]["duplicate_of"] == first
        assert rows[1]["healthy"] and not rows[1]["straggler_reason"]


if __name__ == "__main__":
    test_distribution_reports_shared_user_site_once()
    test_distribution_duplicate_user_site_selection()
    print("PASS: duplicate user sites")
