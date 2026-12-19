"""Completed sweeps signal failed resources in both output formats."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-reliability-exit-")

import contextlib
import io
from unittest.mock import patch

from spendguard import reliability


def test_reliability_failed_resource_exit_codes():
    estimate = {"n_lanes": 1, "n_metered": 1, "metered_cost": 0, "rows": []}
    failures = []
    for group in ("lanes", "metered"):
        for json_mode in (False, True):
            result = {"lanes": {"lane": {"reachable": True}}, "metered": {}, "partial": False}
            result[group]["failed"] = {"reachable": False, "reason": "probe failed", "model": "fixture"}
            args = ["--run"] + (["--json"] if json_mode else [])
            with patch.object(reliability, "sweep_estimate", return_value=estimate), \
                 patch.object(reliability, "sweep", return_value=result), \
                 patch.object(reliability, "_read_health_alert_snapshot", return_value=([], [], None)), \
                 patch.object(reliability, "_persist_health"), \
                 contextlib.redirect_stdout(io.StringIO()):
                code = reliability.main(args)
            if code != 2:
                failures.append((group, json_mode, code))
    assert not failures, failures


if __name__ == "__main__":
    test_reliability_failed_resource_exit_codes()
