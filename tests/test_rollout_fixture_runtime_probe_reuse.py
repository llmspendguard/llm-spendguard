"""An unchanged stand-in launcher needs only one live runtime observation."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-rollout-probe-reuse-", enabled=__name__ == "__main__")

import json
from pathlib import Path
import subprocess
from unittest.mock import patch

from test_rollout_launcher_that_cannot_import_shared_runtime_never_holds_siblings import (
    TwoMachineRollout, shared_runtime_rollout)


def test_rollout_fixture_reuses_immutable_runtime_build():
    with shared_runtime_rollout() as first:
        first_python, first_wheel = first.scratch_python, first.wheel
    with shared_runtime_rollout() as second:
        assert second.scratch_python == first_python
        assert second.wheel == first_wheel


def test_rollout_fixture_reuses_unchanged_launcher_runtime_probe():
    rollout = object.__new__(TwoMachineRollout)
    rollout._loaded_runtime_cache = {}
    launcher = Path(__file__)
    observed = [str(launcher), None]
    completed = subprocess.CompletedProcess(args=[str(launcher)], returncode=0, stdout=json.dumps(observed))
    with patch.object(subprocess, "run", return_value=completed) as started:
        assert rollout.loaded_runtime(launcher) == observed
        assert rollout.loaded_runtime(launcher) == observed
    assert started.call_count == 1, started.call_args_list


if __name__ == "__main__":
    test_rollout_fixture_reuses_immutable_runtime_build()
    test_rollout_fixture_reuses_unchanged_launcher_runtime_probe()
    print("OK unchanged launcher runtime probe is reused")
