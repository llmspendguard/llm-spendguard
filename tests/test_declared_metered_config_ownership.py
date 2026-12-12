"""The declared-metered validator belongs to its configuration module."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-declared-metered-config-ownership-")

from spendguard.store.configuration import config, config_store, declared_metered_config


def test_declared_metered_config_ownership():
    assert config.declared_metered_workloads is declared_metered_config.declared_metered_workloads
    assert config.validate_declared_metered_workloads is declared_metered_config.validate_declared_metered_workloads
    assert not hasattr(config_store, 'declared_metered_workloads')
    assert not hasattr(config_store, 'validate_declared_metered_workloads')


if __name__ == '__main__':
    test_declared_metered_config_ownership()
    print('declared-metered configuration ownership: PASS')
