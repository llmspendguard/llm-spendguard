"""A launcher that cannot import the runtime its install shares never holds the launchers that can.

Stand-in launchers in temporary directories start one real scratch Python. The real preflight stages
a fixture release with pip and runs the real isolated import, so the failure recorded here is the one
the product observes. A launcher standing in for another architecture refuses one dependency, as the
dynamic loader refuses a compiled file built for a different one.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-rollout-unimportable-launcher-", enabled=__name__ == "__main__")

import contextlib
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from unittest.mock import patch

from spendguard.platform import distribution, distribution_user_site
from test_distribution_selected_user_runtime import (
    SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S, build_selected_runtime_dependency_wheel,
    build_selected_runtime_fixture_wheel)
from test_rollout_excluded_interpreter_copy_never_holds_shared_user_site import SharedSiteRollout

COMPILED_DEPENDENCY = "fixture_compiled_dependency"
REFUSED_MODULE_VARIABLE = "STANDIN_LOADER_REFUSES"
LOADER_REFUSAL = "stand-in loader: incompatible architecture"
REAL_PREFLIGHT_EVALUATION = distribution.evaluate_distribution_preflight
REAL_CONFIG_VALUE = distribution.distribution_config_value
REFUSED_ACTION = "preflight-refused"
HELD_ACTION = "preflight-held"
LOADER_STARTUP = f'''import os, sys
class StandInLoader:
    def find_spec(self, name, path=None, target=None):
        if name == os.environ.get({REFUSED_MODULE_VARIABLE!r}):
            raise ImportError({LOADER_REFUSAL!r})
sys.meta_path.insert(0, StandInLoader())
'''


class SharedRuntimeRollout(SharedSiteRollout):
    """Launchers of one install and one user site, preflighted by the product's own code."""

    def __init__(self, root):
        super().__init__(root)
        self.cache = root / "wheel-cache"
        self.cache.mkdir()
        build_selected_runtime_dependency_wheel(self.cache, COMPILED_DEPENDENCY)
        self.wheel, self.wheel_version = build_selected_runtime_fixture_wheel(root, (COMPILED_DEPENDENCY,))
        scratch = root / "scratch-python"
        subprocess.run([sys.executable, "-m", "venv", str(scratch)], check=True, capture_output=True,
                       timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
        self.scratch_python = scratch / "bin" / "python"
        purelib = subprocess.run([str(self.scratch_python), "-I", "-c",
                                  "import sysconfig; print(sysconfig.get_path('purelib'))"],
                                 check=True, capture_output=True, text=True,
                                 timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S).stdout.strip()
        (Path(purelib) / "sitecustomize.py").write_text(LOADER_STARTUP)
        self.user_site = root / "user-site"
        self.user_site.mkdir()
        self.without_pip = set()

    def add_launcher(self, name, *, refuses=""):
        launcher = self.root / "install" / "bin" / name
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text(f"#!/bin/sh\n{REFUSED_MODULE_VARIABLE}={shlex.quote(refuses)} "
                            f"exec {shlex.quote(str(self.scratch_python))} \"$@\"\n")
        launcher.chmod(0o755)
        return self._add(launcher, None, self.user_site)

    def resolve_with_pip(self, python, *_arguments, **_options):
        outcome = {"surface": python, "evaluated": True, "unprovidable_requirements": []}
        if python in self.without_pip:
            outcome.update(error=distribution.DISTRIBUTION_CONSUMER_PIP_MISSING_REASON, consumer_pip_failed=True)
        return outcome

    def preflight(self, wheel, check, dry_run, target, *arguments):
        def config_value(name):
            return (str(self.root / "runtimes") if name == distribution_user_site.USER_SITE_RUNTIME_SETTING
                    else REAL_CONFIG_VALUE(name))
        with patch.object(distribution, "distribution_config_value", side_effect=config_value), \
             patch.object(distribution, "distribution_wheel_cache_path", return_value=self.cache), \
             patch.object(distribution, "distribution_preflight_consumer", side_effect=self.resolve_with_pip):
            _wheel, preflight = REAL_PREFLIGHT_EVALUATION(
                self.wheel, check, dry_run, {**target, "version": self.wheel_version}, *arguments)
        return wheel, preflight


@contextlib.contextmanager
def shared_runtime_rollout():
    with tempfile.TemporaryDirectory() as temporary:
        rollout = SharedRuntimeRollout(Path(temporary).resolve())
        try:
            yield rollout
        finally:
            # A published runtime is read-only; its directories must be writable to be removed.
            for directory, _names, _files in os.walk(rollout.root / "runtimes"):
                os.chmod(directory, 0o755)


def verify_launchers_that_import_the_runtime_move(failing_name, working_names):
    with shared_runtime_rollout() as rollout:
        failing = rollout.add_launcher(failing_name, refuses=COMPILED_DEPENDENCY)
        working = [rollout.add_launcher(name) for name in working_names]
        before, before_rows = rollout.run(dry_run=True)
        # Before the first apply no runtime is staged: the site would move, and no import is claimed either way.
        assert before_rows[min(failing, *working)]["action_taken"] == "would-arm-user-hook-no-pip", before_rows
        assert before["summary"]["pending"] == [], before["summary"]
        observed = {}
        for label, mode in (("apply", {}), ("check", {"check": True}), ("dry-run", {"dry_run": True})):
            result, rows = rollout.run(**mode)
            assert rollout.installed == [working[0]], (label, rollout.installed, rows[working[0]])
            for python in working:
                row = rows[python]
                assert row["on_version"] and row["healthy"] and not row["straggler_reason"], (label, row)
            row = rows[failing]
            assert row["action_taken"] == REFUSED_ACTION, (label, row)
            assert not row["on_version"] and not row["healthy"], (label, row)
            # The launcher starts from the moved site, and that alone must not read as converged.
            assert row["probe"]["gate_enforcing"] and LOADER_REFUSAL in row["straggler_reason"], (label, row)
            assert "spendguard distribute runs again" in row["straggler_reason"], (label, row)
            assert "Traceback" in row["runtime_import_error"], (label, row)
            assert result["summary"]["stragglers"] == [failing], (label, result["summary"])
            assert result["summary"]["pending"] == [] and result["exit_code"] != 0, (label, result["summary"])
            assert LOADER_REFUSAL in distribution.render_distribution_table(result), label
            observed[label] = (row["straggler_reason"], row["runtime_import_error"], result["exit_code"])
            if label == "apply":
                assert all(rollout.restart_refusals[python] is None for python in working), rollout.restart_refusals
                assert rollout.restart_refusals[failing], rollout.restart_refusals
        assert len(set(observed.values())) == 1, observed
        undetermined = [entry["surface"] for entry in before["preflight"]["surfaces"] if entry.get("runtime_import")]
        assert sorted(undetermined) == sorted([failing, *working]), before["preflight"]


def test_launchers_that_import_the_runtime_move_when_a_later_sibling_cannot():
    verify_launchers_that_import_the_runtime_move("python-c", ("python-a", "python-b"))


def test_launchers_that_import_the_runtime_move_when_the_first_sibling_cannot():
    verify_launchers_that_import_the_runtime_move("python-a", ("python-b", "python-c"))


def test_site_is_untouched_when_no_launcher_imports_the_runtime():
    with shared_runtime_rollout() as rollout:
        launchers = [rollout.add_launcher(name, refuses=COMPILED_DEPENDENCY) for name in ("python-a", "python-b")]
        result, rows = rollout.run()
        assert rollout.installed == [], rollout.installed
        assert all(rows[python]["action_taken"] == REFUSED_ACTION and LOADER_REFUSAL in rows[python]["straggler_reason"]
                   for python in launchers), rows
        assert result["summary"]["stragglers"] == launchers and result["exit_code"] != 0, result["summary"]


def test_failure_that_is_not_an_import_of_the_shared_runtime_still_holds():
    with shared_runtime_rollout() as rollout:
        working, failing = (rollout.add_launcher(name) for name in ("python-a", "python-b"))
        rollout.without_pip.add(failing)
        result, rows = rollout.run()
        assert rollout.installed == [], rollout.installed
        assert rows[working]["action_taken"] == HELD_ACTION and rows[working]["held_by"] == [failing], rows[working]
        assert rows[failing]["action_taken"] == REFUSED_ACTION and result["exit_code"] != 0, rows[failing]


if __name__ == "__main__":
    test_launchers_that_import_the_runtime_move_when_a_later_sibling_cannot()
    test_launchers_that_import_the_runtime_move_when_the_first_sibling_cannot()
    test_site_is_untouched_when_no_launcher_imports_the_runtime()
    test_failure_that_is_not_an_import_of_the_shared_runtime_still_holds()
    print("OK a launcher that cannot import the shared runtime is reported and holds no sibling that can")
