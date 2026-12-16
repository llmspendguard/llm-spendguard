"""Unproved distribution sites hold only targets they may share."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribute-unproved-site-")

from _distribution_runtime_dependency_fixture import (
    DISTRIBUTION_PIN_NEW_VERSION, distribution_fleet_real_venv_case,
)


def test_distribution_missing_import_only_holds_shared_site():
    result, rows, pythons, versions, _, _ = distribution_fleet_real_venv_case(
        [{0, 1}, {0, 1}], broken_import=True)
    assert 'import_source_unproven' in rows[pythons[1]]['straggler_reason'], result
    assert 'spendguard' in rows[pythons[1]]['straggler_reason'], result
    assert rows[pythons[0]]['action_taken'] != 'preflight-held', result
    assert versions[0] == DISTRIBUTION_PIN_NEW_VERSION, result


def test_distribution_missing_import_holds_its_shared_site():
    result, rows, pythons, _, _, _ = distribution_fleet_real_venv_case(
        [{0, 1}, {0, 1}], broken_import=True, broken_shared_site=True)
    assert 'import_source_unproven' in rows[pythons[1]]['straggler_reason'], result
    assert rows[pythons[1]]['probe']['site_packages'], result
    assert rows[pythons[0]]['action_taken'] == 'preflight-held', result
    assert pythons[1] in rows[pythons[0]]['straggler_reason'], result
    assert 'target could not be determined' not in rows[pythons[0]]['straggler_reason'], result


def test_distribution_unstartable_interpreter_names_undetermined_target():
    result, rows, pythons, _, _, _ = distribution_fleet_real_venv_case(
        [{0, 1}, {0, 1}], cannot_start=True)
    assert rows[pythons[0]]['action_taken'] == 'preflight-held', result
    assert 'target could not be determined' in rows[pythons[0]]['straggler_reason'], result
    assert 'target could not be determined' in rows[pythons[1]]['straggler_reason'], result
    assert pythons[1] in rows[pythons[0]]['straggler_reason'], result


if __name__ == '__main__':
    test_distribution_missing_import_only_holds_shared_site()
    test_distribution_missing_import_holds_its_shared_site()
    test_distribution_unstartable_interpreter_names_undetermined_target()
