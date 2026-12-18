"""The shared-site case installs its editable release only into the retained site."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-distribution-shared-site-editable-reuse-')

from unittest.mock import patch

import _distribution_runtime_dependency_fixture as distribution_shared_site_fixture

DISTRIBUTION_SHARED_SITE_EXPECTED_EDITABLE_INSTALLS = 1


def test_distribution_shared_site_installs_editable_release_once():
    original_command = distribution_shared_site_fixture.apply_fixture_command
    editable_installs = []

    def count_distribution_shared_site_editable_installs(*arguments, **kwargs):
        if arguments[1:4] == ('-m', 'pip', 'install') and '-e' in arguments:
            editable_installs.append(arguments)
        return original_command(*arguments, **kwargs)

    with patch.object(distribution_shared_site_fixture, 'apply_fixture_command',
                      side_effect=count_distribution_shared_site_editable_installs):
        result, _, _, _, _, _ = (
            distribution_shared_site_fixture.distribution_fleet_real_venv_case(
                [{0, 1}, {0}], shared_venv_site=True))
    assert result['exit_code'] != 0
    assert len(editable_installs) == DISTRIBUTION_SHARED_SITE_EXPECTED_EDITABLE_INSTALLS, editable_installs


if __name__ == '__main__':
    test_distribution_shared_site_installs_editable_release_once()
