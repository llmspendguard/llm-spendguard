"""A launcher observation cannot survive a rollout action that changes its startup."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-rollout-reprobe-", enabled=__name__ == "__main__")

import json
from pathlib import Path
import shlex
import subprocess
import tempfile
from unittest.mock import patch

from test_rollout_excluded_interpreter_copy_never_holds_shared_user_site import SharedSiteRollout
from test_rollout_launcher_that_cannot_import_shared_runtime_never_holds_siblings import TwoMachineRollout


def test_rollout_fixture_reprobes_after_product_action_changes_launcher():
    rollout = object.__new__(TwoMachineRollout)
    rollout._loaded_runtime_cache = {}
    with tempfile.TemporaryDirectory() as temporary:
        launcher = Path(temporary) / "changing-launcher"

        def write_launcher(version):
            launcher.write_text("#!/bin/sh\nprintf '%s\\n' " +
                                shlex.quote(json.dumps([str(launcher), version])) + "\n")
            launcher.chmod(0o755)

        write_launcher("before")
        real_run = subprocess.run
        with patch.object(subprocess, "run", wraps=real_run) as started:
            assert rollout.loaded_runtime(launcher)[1] == "before"
            assert rollout.loaded_runtime(launcher)[1] == "before"
            assert started.call_count == 1, started.call_args_list
            with patch.object(SharedSiteRollout, "run", return_value=None):
                rollout.run(check=True)
                assert rollout.loaded_runtime(launcher)[1] == "before"
                assert started.call_count == 1, started.call_args_list
                write_launcher("after")
                rollout.run()
            assert rollout.loaded_runtime(launcher)[1] == "after"
            assert started.call_count == 2, started.call_args_list


if __name__ == "__main__":
    test_rollout_fixture_reprobes_after_product_action_changes_launcher()
    print("OK rollout action invalidates cached launcher observation")
