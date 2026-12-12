"""The lane controls round-trip through config and reach probe scheduling offline."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-config-lane-settings-roundtrip-')
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

if __name__ == "__main__" and len(sys.argv) == 1:
    for case in ("probe", "codex", "invalid", "merge", "restart"):
        with tempfile.TemporaryDirectory(prefix="spendguard-lane-roundtrip-") as home:
            environment = os.environ.copy()
            environment["HOME"] = home
            environment["SPENDGUARD_HOME"] = str(Path(home) / "spendguard")
            subprocess.run([sys.executable, __file__, case], env=environment, check=True)
    raise SystemExit(0)

from spendguard import config, setup
from spendguard.platform import lanes

PROBE_SECONDS = 60
CODEX_LIMIT = 50
LANE_NAME = "grok"

assert os.environ.get("SPENDGUARD_HOME")
assert config.HOME.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())


def verify_lane_setting_roundtrip():
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        result = setup.cmd_config(["set", "reliability.lane_timeouts_s", json.dumps({LANE_NAME: PROBE_SECONDS})])
        listing = setup.cmd_config([])
    assert result == listing == 0, output.getvalue()
    assert "lane_timeouts_s" in output.getvalue() and str(PROBE_SECONDS) in output.getvalue()
    with patch.object(lanes, "_run_lane_probe", return_value={}) as probe:
        lanes._scheduled_lane_probe(LANE_NAME, object(), None, None)
    assert probe.call_args.args[2] == PROBE_SECONDS


def verify_codex_setting_roundtrip():
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        result = setup.cmd_config(["set", "dispatch.lane_concurrency_codex", str(CODEX_LIMIT)])
        listing = setup.cmd_config([])
    assert result == listing == 0, output.getvalue()
    assert "lane_concurrency_codex" in output.getvalue() and str(CODEX_LIMIT) in output.getvalue()
    assert int(config._cfg_get("dispatch", "lane_concurrency_codex", None)) == CODEX_LIMIT


def verify_invalid_lane_timeout_settings():
    for entry in ({LANE_NAME: "oops"}, {LANE_NAME: -1}, {LANE_NAME: float("inf")},
                  {"not-a-lane": PROBE_SECONDS}, {LANE_NAME: True}, []):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = setup.cmd_config(["set", "reliability.lane_timeouts_s", json.dumps(entry)])
        assert result == 2 and "cannot set" in output.getvalue(), (entry, output.getvalue())
        assert not config.CONFIG_JSON.exists()
    for entry in ({LANE_NAME: "oops"}, {LANE_NAME: -1}, {LANE_NAME: float("inf")}, []):
        with patch.object(config, "_cfg_get", return_value=entry), \
                patch.object(lanes, "_run_lane_probe", return_value={}) as probe:
            row = lanes._scheduled_lane_probe(LANE_NAME, object(), None, None)
        assert probe.call_args.args[2] == lanes._LANE_DEFAULT_TIMEOUT_S
        assert "ignored" in row["configuration_warning"]


def verify_lane_timeout_merge():
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        assert setup.cmd_config(["set", "reliability.lane_timeouts_s", json.dumps({"gemini": PROBE_SECONDS})]) == 0
        assert setup.cmd_config(["set", "reliability.lane_timeouts_s", json.dumps({LANE_NAME: PROBE_SECONDS})]) == 0
    assert config._cfg_get("reliability", "lane_timeouts_s", {}) == {"gemini": PROBE_SECONDS, LANE_NAME: PROBE_SECONDS}
    assert "gemini" in output.getvalue().splitlines()[-1]
    assert setup.cmd_config(["set", "reliability.lane_timeouts_s", json.dumps({LANE_NAME: None})]) == 0
    assert config._cfg_get("reliability", "lane_timeouts_s", {}) == {"gemini": PROBE_SECONDS}
    assert setup.cmd_config(["set", "reliability.probe_models", json.dumps({"a": "x"})]) == 0
    assert setup.cmd_config(["set", "reliability.probe_models", json.dumps({"b": "y"})]) == 0
    assert config._cfg_get("reliability", "probe_models", {}) == {"b": "y"}


def verify_pool_sizing_restart_notice():
    for setting in ("advisor.codex_daemon_pool_size", "dispatch.global_concurrency",
                    "dispatch.lane_concurrency_codex"):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert setup.cmd_config(["set", setting, str(CODEX_LIMIT)]) == 0
        assert "Restart the pool owner" in output.getvalue(), (setting, output.getvalue())


if __name__ == "__main__":
    {"probe": verify_lane_setting_roundtrip, "codex": verify_codex_setting_roundtrip,
     "invalid": verify_invalid_lane_timeout_settings, "merge": verify_lane_timeout_merge,
     "restart": verify_pool_sizing_restart_notice}[sys.argv[1]]()
    print("PASS", sys.argv[1])
