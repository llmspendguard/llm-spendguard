"""Fleet cases share their offline release wheel without sharing consumers."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-distribution-fleet-wheel-reuse-')

from unittest.mock import patch

import _distribution_runtime_dependency_fixture as distribution_fleet_fixture

DISTRIBUTION_FLEET_REUSE_CASE_COUNT = 2
DISTRIBUTION_FLEET_REUSE_EXPECTED_WHEEL_BUILDS = 1


def test_distribution_fleet_release_wheel_is_built_once():
    original_command = distribution_fleet_fixture.apply_fixture_command
    wheel_builds = []

    def count_distribution_fleet_wheel_builds(*arguments, **kwargs):
        if arguments[1:4] == ('-m', 'pip', 'wheel'):
            wheel_builds.append(arguments)
        return original_command(*arguments, **kwargs)

    with patch.object(distribution_fleet_fixture, 'apply_fixture_command',
                      side_effect=count_distribution_fleet_wheel_builds):
        for _ in range(DISTRIBUTION_FLEET_REUSE_CASE_COUNT):
            result, _, _, versions, _, _ = distribution_fleet_fixture.distribution_fleet_real_venv_case([{0, 1}])
            assert result['exit_code'] == 0, result
            assert versions == [distribution_fleet_fixture.DISTRIBUTION_PIN_NEW_VERSION]
    assert len(wheel_builds) == DISTRIBUTION_FLEET_REUSE_EXPECTED_WHEEL_BUILDS, wheel_builds


if __name__ == '__main__':
    test_distribution_fleet_release_wheel_is_built_once()
