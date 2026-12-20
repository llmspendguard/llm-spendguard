"""Interactive setup must enforce the same snapshot removal minimum as config set."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from unittest.mock import patch

from spendguard import config, config_schema, setup


def test_init_rejects_nonpositive_snapshot_removal_limit():
    setting = next(s for s in config_schema.SETTINGS if s["key"] == "full_snapshot_removals_per_tick")
    with patch.object(config_schema, "SETTINGS", [setting]), \
            patch("builtins.input", return_value="0"), \
            patch.object(setup, "_scaffold_keys_env", return_value=(config.KEYS_ENV, False)), \
            patch.object(setup, "_preflight_keys", return_value={}), \
            patch.object(setup, "_autowire_lanes", return_value={}), \
            patch.object(setup, "_run_integration_installers", return_value={}), \
            patch.object(setup, "_setup_summary_card"):
        assert setup.cmd_init(["--local"]) == 0
    assert config._cfg().get("advisor", {}).get(setting["key"]) is None
    assert setup.set_declared_configuration_value("advisor." + setting["key"], "0") == 2


if __name__ == "__main__":
    test_init_rejects_nonpositive_snapshot_removal_limit()
