"""Each launcher of a shared user site starts from its own runtime, and one without never holds the others.

Stand-in launchers in temporary directories start one real scratch Python. The real preflight stages
a fixture release with pip and runs the real isolated import, so the failure recorded here is the one
the product observes. A launcher standing in for another architecture refuses one dependency, as the
dynamic loader refuses a compiled file built for a different one. A launcher standing in for a second
running architecture reports another machine, so the release needs another dependency file there, and it
starts from the user site through the hook the product writes.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-rollout-unimportable-launcher-", enabled=__name__ == "__main__")

import contextlib
from concurrent.futures import ProcessPoolExecutor
import json
import multiprocessing
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from unittest.mock import patch

from spendguard.platform import distribution, distribution_user_site, setup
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
MACHINE_VARIABLE = "STANDIN_RUNNING_MACHINE"
USER_SITE_VARIABLE = "STANDIN_USER_SITE"
FIRST_MACHINE, SECOND_MACHINE = "standin-machine-one", "standin-machine-two"
FIRST_MACHINE_DEPENDENCY, SECOND_MACHINE_DEPENDENCY = "fixture_machine_one_file", "fixture_machine_two_file"
LOADED_RUNTIME_PROBE = ("import json, spendguard; "
                        "print(json.dumps([spendguard.__file__, spendguard.__version__]))")
LOADER_STARTUP = f'''import os, platform, sys
class StandInLoader:
    def find_spec(self, name, path=None, target=None):
        if name == os.environ.get({REFUSED_MODULE_VARIABLE!r}):
            raise ImportError({LOADER_REFUSAL!r})
sys.meta_path.insert(0, StandInLoader())
if os.environ.get({MACHINE_VARIABLE!r}):
    platform.machine = lambda: os.environ[{MACHINE_VARIABLE!r}]
standin_hook = os.path.join(os.environ.get({USER_SITE_VARIABLE!r}, ""), "usercustomize.py")
if not sys.flags.isolated and os.path.isfile(standin_hook):
    exec(compile(open(standin_hook).read(), standin_hook, "exec"), dict(__name__="usercustomize"))
'''
MAX_ROLLOUT_SCENARIO_WORKERS = 4
ROLLOUT_SCENARIO_START_METHOD = "fork"
STANDIN_LOADER_STARTUP_MODULE = "rollout_standin_loader_startup"

_SHARED_ROLLOUT_BUILD = None


def shared_rollout_build(requirements):
    """Reuse immutable fixture wheels and a launcher interpreter across rollout cases."""
    global _SHARED_ROLLOUT_BUILD
    if _SHARED_ROLLOUT_BUILD is None:
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name).resolve()
        scratch = root / "scratch-python"
        subprocess.run([sys.executable, "-m", "venv", str(scratch)], check=True, capture_output=True,
                       timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
        scratch_python = scratch / "bin" / "python"
        purelib = subprocess.run([str(scratch_python), "-I", "-c",
                                  "import sysconfig; print(sysconfig.get_path('purelib'))"],
                                 check=True, capture_output=True, text=True,
                                 timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S).stdout.strip()
        # A base interpreter may import its own sitecustomize before the venv's. A .pth
        # executes from this venv's site directory even when that name is already taken.
        (Path(purelib) / f"{STANDIN_LOADER_STARTUP_MODULE}.py").write_text(LOADER_STARTUP)
        (Path(purelib) / f"{STANDIN_LOADER_STARTUP_MODULE}.pth").write_text(
            f"import {STANDIN_LOADER_STARTUP_MODULE}\n")
        _SHARED_ROLLOUT_BUILD = (temporary, scratch_python, {})
    temporary, scratch_python, wheels = _SHARED_ROLLOUT_BUILD
    requirements = tuple(requirements)
    if requirements not in wheels:
        wheel_root = Path(tempfile.mkdtemp(dir=temporary.name))
        wheels[requirements] = build_selected_runtime_fixture_wheel(wheel_root, requirements)
    return scratch_python, *wheels[requirements]


class SharedRuntimeRollout(SharedSiteRollout):
    """Launchers of one install and one user site, preflighted by the product's own code."""

    def __init__(self, root):
        super().__init__(root)
        self.cache = root / "wheel-cache"
        self.cache.mkdir()
        build_selected_runtime_dependency_wheel(self.cache, COMPILED_DEPENDENCY)
        self.scratch_python, self.wheel, self.wheel_version = shared_rollout_build((COMPILED_DEPENDENCY,))
        self.user_site = root / "user-site"
        self.user_site.mkdir()
        self.without_pip = set()

    def add_launcher(self, name, *, refuses="", machine=""):
        launcher = self.root / "install" / "bin" / name
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text(f"#!/bin/sh\n{REFUSED_MODULE_VARIABLE}={shlex.quote(refuses)} "
                            f"{MACHINE_VARIABLE}={shlex.quote(machine)} "
                            f"{USER_SITE_VARIABLE}={shlex.quote(str(self.user_site))} "
                            f"PYTHONUSERBASE={shlex.quote(str(self.root / 'user-base'))} "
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
def shared_runtime_rollout(rollout_kind=SharedRuntimeRollout):
    with tempfile.TemporaryDirectory() as temporary:
        rollout = rollout_kind(Path(temporary).resolve())
        try:
            yield rollout
        finally:
            # A published runtime is read-only; its directories must be writable to be removed.
            for directory, _names, _files in os.walk(rollout.root / "runtimes"):
                os.chmod(directory, 0o755)


def assert_standin_loader_refuses_dependency(failing):
    started = subprocess.run([failing, "-I", "-c", f"import {COMPILED_DEPENDENCY}"],
                             capture_output=True, text=True, timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
    assert started.returncode != 0 and LOADER_REFUSAL in started.stderr, started.stderr


def verify_launchers_that_import_the_runtime_move(failing_name, working_names):
    with shared_runtime_rollout() as rollout:
        failing = rollout.add_launcher(failing_name, refuses=COMPILED_DEPENDENCY)
        working = [rollout.add_launcher(name) for name in working_names]
        assert_standin_loader_refuses_dependency(failing)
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
            assert "Traceback" in row["own_runtime_error"], (label, row)
            assert result["summary"]["stragglers"] == [failing], (label, result["summary"])
            assert result["summary"]["pending"] == [] and result["exit_code"] != 0, (label, result["summary"])
            assert LOADER_REFUSAL in distribution.render_distribution_table(result), label
            observed[label] = (row["straggler_reason"], row["own_runtime_error"], result["exit_code"])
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


class TwoMachineRollout(SharedRuntimeRollout):
    """Launchers with different running machines, started through the hook the product writes."""

    def __init__(self, root):
        super().__init__(root)
        self._loaded_runtime_cache = {}
        for dependency in (FIRST_MACHINE_DEPENDENCY, SECOND_MACHINE_DEPENDENCY):
            build_selected_runtime_dependency_wheel(self.cache, dependency)
        _python, self.wheel, self.wheel_version = shared_rollout_build((
            f'{FIRST_MACHINE_DEPENDENCY}; platform_machine == "{FIRST_MACHINE}"',
            f'{SECOND_MACHINE_DEPENDENCY}; platform_machine == "{SECOND_MACHINE}"'))
        # The product's installer resolves the user site itself; the stand-ins keep it inside this root.
        self.user_site = Path(subprocess.run(
            [str(self.scratch_python), "-c", "import site; print(site.getusersitepackages())"],
            env={**os.environ, "PYTHONUSERBASE": str(root / "user-base")}, check=True, capture_output=True,
            text=True, timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S).stdout.strip())
        assert self.user_site.is_relative_to(root), self.user_site
        self.user_site.mkdir(parents=True)

    def loaded_runtime(self, python):
        if python not in self._loaded_runtime_cache:
            started = subprocess.run([str(python), "-c", LOADED_RUNTIME_PROBE], capture_output=True, text=True,
                                     timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
            self._loaded_runtime_cache[python] = (json.loads(started.stdout) if started.returncode == 0
                                                  else (None, None))
        return self._loaded_runtime_cache[python]

    def run(self, **mode):
        # Apply can fold, restore, install, or refresh a hook; check and dry-run are read-only.
        changes_startup = not (mode.get("check") or mode.get("dry_run"))
        if changes_startup:
            self._loaded_runtime_cache.clear()
        try:
            return super().run(**mode)
        finally:
            if changes_startup:
                self._loaded_runtime_cache.clear()

    def probe(self, python, policy):
        observed = super().probe(python, policy)
        loaded, version = self.loaded_runtime(python)
        if version == self.wheel_version:
            observed["import_path"] = loaded
        return observed

    def install_framework(self, python, *_arguments):
        # A venv ignores its user site, so the product's own start-up check cannot see this hook.
        try:
            with patch.object(setup, "_startup_gate_active", return_value=True), \
                 patch.object(setup, "_sdk_gate_states", return_value=dict.fromkeys(setup._GATED_SDKS, "absent")):
                assert distribution_user_site.install_selected_distribution_user_hook(
                    python, self.wheel, self.wheel_version, self.root / "runtimes", setup._install_hook_source_path,
                    SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S, wheel_cache=self.cache) == 0
            return super().install_framework(python)
        finally:
            self._loaded_runtime_cache.clear()


def verify_each_machine_starts_from_its_own_runtime(first_name, second_name):
    with shared_runtime_rollout(TwoMachineRollout) as rollout:
        launchers = {rollout.add_launcher(first_name, machine=FIRST_MACHINE): FIRST_MACHINE_DEPENDENCY,
                     rollout.add_launcher(second_name, machine=SECOND_MACHINE): SECOND_MACHINE_DEPENDENCY}
        for label, mode in (("apply", {}), ("check", {"check": True}), ("dry-run", {"dry_run": True})):
            result, rows = rollout.run(**mode)
            assert rollout.installed == [min(launchers)], (label, rollout.installed, rows[min(launchers)]["straggler_reason"])
            loaded = {}
            for python, dependency in launchers.items():
                row = rows[python]
                assert row["on_version"] and row["healthy"] and not row["straggler_reason"], (label, row)
                loaded[python] = Path(rollout.loaded_runtime(python)[0]).parent.parent
                assert (loaded[python] / dependency).is_dir(), (label, python, loaded)
            assert len(set(loaded.values())) == len(launchers), (label, loaded)
            assert result["summary"]["stragglers"] == [] and result["summary"]["pending"] == [], (label, result["summary"])
            if label == "apply":
                assert set(rollout.restart_refusals.values()) == {None}, rollout.restart_refusals


def test_launchers_with_different_running_machines_each_converge_on_their_own_runtime():
    verify_each_machine_starts_from_its_own_runtime("python-a", "python-b")
    verify_each_machine_starts_from_its_own_runtime("python-b", "python-a")


def verify_launcher_without_loadable_files_is_reported(failing_name, working_name):
    with shared_runtime_rollout(TwoMachineRollout) as rollout:
        working = rollout.add_launcher(working_name, machine=FIRST_MACHINE)
        failing = rollout.add_launcher(failing_name, machine=SECOND_MACHINE, refuses=SECOND_MACHINE_DEPENDENCY)
        for label, mode in (("apply", {}), ("check", {"check": True}), ("dry-run", {"dry_run": True})):
            result, rows = rollout.run(**mode)
            assert rollout.installed == [working], (label, rollout.installed)
            assert rows[working]["on_version"] and not rows[working]["straggler_reason"], (label, rows[working])
            # It still starts, from the sibling's runtime, and that must not read as converged.
            assert rollout.loaded_runtime(failing) == rollout.loaded_runtime(working), label
            row = rows[failing]
            assert row["action_taken"] == REFUSED_ACTION and not row["on_version"], (label, row)
            assert "spendguard distribute runs again" in row["straggler_reason"], (label, row)
            assert result["summary"]["stragglers"] == [failing] and result["exit_code"] != 0, (label, result["summary"])
            if label == "apply":
                assert LOADER_REFUSAL in row["straggler_reason"], row
                assert rollout.restart_refusals[working] is None and rollout.restart_refusals[failing], \
                    rollout.restart_refusals


def test_launcher_without_a_runtime_of_its_own_is_reported_in_every_mode():
    verify_launcher_without_loadable_files_is_reported("python-b", "python-a")
    verify_launcher_without_loadable_files_is_reported("python-a", "python-b")


def test_launcher_that_cannot_stage_its_runtime_holds_no_sibling():
    for working_name, failing_name in (("python-a", "python-b"), ("python-b", "python-a")):
        with shared_runtime_rollout() as rollout:
            working, failing = rollout.add_launcher(working_name), rollout.add_launcher(failing_name)
            rollout.without_pip.add(failing)
            result, rows = rollout.run()
            assert rollout.installed == [working] and rows[working]["on_version"], rows[working]
            assert rollout.restart_refusals[working] is None, rollout.restart_refusals


def test_interpreter_that_was_never_identified_still_holds():
    with shared_runtime_rollout() as rollout:
        working = rollout.add_launcher("python-a")
        unidentified = rollout.root / "unidentified"
        with patch.object(distribution, "distribution_unproved_target_identities",
                          return_value=[(str(unidentified), str(rollout.user_site), "unidentified")]):
            _result, rows = rollout.run()
        assert rollout.installed == [] and rows[working]["action_taken"] == HELD_ACTION, rows[working]


if __name__ == "__main__":
    shared_rollout_build((COMPILED_DEPENDENCY,))
    shared_rollout_build((f'{FIRST_MACHINE_DEPENDENCY}; platform_machine == "{FIRST_MACHINE}"',
                          f'{SECOND_MACHINE_DEPENDENCY}; platform_machine == "{SECOND_MACHINE}"'))
    with ProcessPoolExecutor(max_workers=MAX_ROLLOUT_SCENARIO_WORKERS,
                             mp_context=multiprocessing.get_context(ROLLOUT_SCENARIO_START_METHOD)) as pool:
        cases = [
            pool.submit(test_launchers_that_import_the_runtime_move_when_a_later_sibling_cannot),
            pool.submit(test_launchers_that_import_the_runtime_move_when_the_first_sibling_cannot),
            pool.submit(test_site_is_untouched_when_no_launcher_imports_the_runtime),
            pool.submit(test_launchers_with_different_running_machines_each_converge_on_their_own_runtime),
            pool.submit(test_launcher_without_a_runtime_of_its_own_is_reported_in_every_mode),
            pool.submit(test_launcher_that_cannot_stage_its_runtime_holds_no_sibling),
            pool.submit(test_interpreter_that_was_never_identified_still_holds),
        ]
        for case in cases:
            case.result()
    print("OK each launcher starts from its own runtime, and one without is reported and holds no sibling")
