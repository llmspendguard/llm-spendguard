#!/usr/bin/env python3
"""Run the selected suite in the clean CI-like interpreter."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import uuid
from tempfile import TemporaryDirectory

PREPUSH_ROOT = Path(__file__).resolve().parents[2]
HOOK_FREE_TEST_VENV_ROLES = runpy.run_path(str(
    PREPUSH_ROOT / 'src' / 'spendguard' / 'platform' / 'hook_free_venv_roles.py'))['HOOK_FREE_TEST_VENV_ROLES']
PREPUSH_CACHE = PREPUSH_ROOT / HOOK_FREE_TEST_VENV_ROLES['prepush_ci']
PREPUSH_STAMP = PREPUSH_CACHE / '.dependency-fingerprint'
PREPUSH_DEPENDENCY_INPUTS = ('pyproject.toml', 'uv.lock', 'requirements.lock', '.github/workflows/ci.yml')
PREPUSH_CI_EXTRAS = '.[openai,anthropic,otel,chat,dev]'
PREPUSH_PYDANTIC_FLOOR = 'pydantic>=2'
PREPUSH_RUNNER = PREPUSH_ROOT / 'scripts' / 'test' / 'chunked_suite.py'
PREPUSH_VENV_INTERPRETER = Path('bin') / 'python'
PREPUSH_ARMED_PROBE_TIMEOUT_SECONDS = 60
PREPUSH_SHADOW_BUDGET_ENV = 'SPENDGUARD_TEST_SHADOW_BUDGET_SECONDS'
PREPUSH_SHADOW_BUDGET_SECONDS = 5.0
PREPUSH_SHADOW_TIMEOUT_RECORD_FRACTION = 0.2
PREPUSH_SHADOW_POLL_SECONDS = 0.01
PREPUSH_HOOK_NAMES = ('sitecustomize.py', 'usercustomize.py')
PREPUSH_SELECTION_ENV = 'SPENDGUARD_TEST_SELECTION_FILE'


def prepush_dependency_fingerprint(root):
    digest = hashlib.sha256()
    for name in PREPUSH_DEPENDENCY_INPUTS:
        path = root / name
        digest.update(name.encode())
        if path.exists():
            digest.update(path.read_bytes())
    digest.update(sys.version.encode())
    return digest.hexdigest()


def verify_prepush_hook_absence(python, env):
    probe = ('import json, site; print(json.dumps({'
             '"directories": [*site.getsitepackages(), site.getusersitepackages()]}))')
    result = subprocess.run([str(python), '-c', probe], env=env, text=True, capture_output=True, check=True)
    sites = json.loads(result.stdout)
    for directory in sites['directories']:
        for name in PREPUSH_HOOK_NAMES:
            path = Path(directory) / name
            if path.exists():
                raise RuntimeError(f'startup hook present: {path}')


def prepush_installed_requirement_gaps():
    """Resolve the install's requirements against this interpreter's installed metadata."""
    import importlib.metadata as metadata
    import tomllib
    try:
        from packaging.requirements import Requirement
        from packaging.utils import canonicalize_name
    except ImportError:
        try:
            from pip._vendor.packaging.requirements import Requirement
            from pip._vendor.packaging.utils import canonicalize_name
        except ImportError:
            return ['packaging requirement parser unavailable']
    project = tomllib.loads((PREPUSH_ROOT / 'pyproject.toml').read_text())['project']
    extras = PREPUSH_CI_EXTRAS.removeprefix('.[').removesuffix(']').split(',')
    declared = [*project['dependencies'], *(item for extra in extras
                for item in project['optional-dependencies'][extra])]
    pending = [Requirement(project['name'] + PREPUSH_CI_EXTRAS.removeprefix('.')),
               Requirement(PREPUSH_PYDANTIC_FLOOR)]
    pending.extend(requirement for raw in declared if not (requirement := Requirement(raw)).marker
                   or requirement.marker.evaluate())
    visited = set()
    gaps = set()
    while pending:
        requirement = pending.pop()
        try:
            installed = metadata.distribution(requirement.name)
        except metadata.PackageNotFoundError:
            gaps.add(str(requirement))
            continue
        if requirement.specifier and not requirement.specifier.contains(installed.version, prereleases=True):
            gaps.add(f'{requirement} (installed {installed.version})')
        key = (canonicalize_name(requirement.name), tuple(sorted(requirement.extras)))
        if key in visited:
            continue
        visited.add(key)
        for raw in installed.requires or ():
            dependency = Requirement(raw)
            if not dependency.marker or any(dependency.marker.evaluate({'extra': extra})
                                            for extra in ('', *requirement.extras)):
                pending.append(dependency)
    return sorted(gaps)


def prepush_requirement_gaps(python, env):
    probe = ("import json, runpy; print(json.dumps(runpy.run_path("
             + repr(str(Path(__file__).resolve())) + ")['prepush_installed_requirement_gaps']()))")
    result = subprocess.run([str(python), '-I', '-c', probe], env=env, text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


def prepare_prepush_clean_interpreter(env):
    from spendguard.platform.setup import HOOK_FREE_VENV_MARKER
    fingerprint = prepush_dependency_fingerprint(PREPUSH_ROOT)
    python = PREPUSH_CACHE / PREPUSH_VENV_INTERPRETER
    reusable = python.exists() and PREPUSH_STAMP.exists() and PREPUSH_STAMP.read_text() == fingerprint
    if reusable:
        try:
            gaps = prepush_requirement_gaps(python, env)
        except (OSError, subprocess.CalledProcessError, ValueError) as error:
            gaps = [f'could not inspect installed requirements: {error}']
        if gaps:
            print(f'[hook-less CI] rebuilding incomplete environment: {", ".join(gaps)}', flush=True)
            reusable = False
    if not reusable:
        if PREPUSH_CACHE.exists():
            shutil.rmtree(PREPUSH_CACHE)
        subprocess.run([sys.executable, '-m', 'venv', str(PREPUSH_CACHE)], env=env, check=True)
        (PREPUSH_CACHE / HOOK_FREE_VENV_MARKER).touch()
        subprocess.run([str(python), '-m', 'pip', 'install', '-e', PREPUSH_CI_EXTRAS,
                        PREPUSH_PYDANTIC_FLOOR], cwd=PREPUSH_ROOT, env=env, check=True)
        gaps = prepush_requirement_gaps(python, env)
        if gaps:
            raise RuntimeError(f'incomplete installed requirements: {", ".join(gaps)}')
        PREPUSH_STAMP.write_text(fingerprint)
    (PREPUSH_CACHE / HOOK_FREE_VENV_MARKER).touch()
    verify_prepush_hook_absence(python, env)
    return python


def prepush_development_interpreter_path():
    """The interpreter of the development venv `spendguard distribute` arms, resolved by the same rule.

    That venv is `distribute.dev_venv` under the canonical (main) checkout. A linked worktree's own venv is
    deliberately disarmed by distribute, so the hooked leg never runs it, even when this checkout is a worktree.
    """
    from spendguard.platform import distribution
    common_git_directory, error = distribution.distribution_common_git_directory(PREPUSH_ROOT)
    if error:
        raise RuntimeError(f'cannot resolve the main checkout of {PREPUSH_ROOT}: {error}')
    return distribution.distribution_configured_dev_venv(common_git_directory.parent) / PREPUSH_VENV_INTERPRETER


def prepare_prepush_armed_development_interpreter():
    """Return the hooked leg's interpreter only once its spendguard startup gate is proved active."""
    from spendguard.platform import setup
    python = prepush_development_interpreter_path()
    if not python.is_file():
        raise RuntimeError(f'hooked development interpreter is missing: {python} '
                           f'(configured by distribute.dev_venv; create it or run `spendguard distribute`)')
    if not setup._startup_gate_active(str(python), timeout=PREPUSH_ARMED_PROBE_TIMEOUT_SECONDS):
        raise RuntimeError(f'hooked development interpreter is not armed: {python} has no active spendguard '
                           f'startup gate; arm it with `spendguard distribute` or '
                           f'`spendguard install-hook --venv {python.parents[1]}`, then push again')
    return python


def run_prepush_suite_leg(label, python, env):
    print(f'[{label}] starting', flush=True)
    result = subprocess.run([str(python), str(PREPUSH_RUNNER)], cwd=PREPUSH_ROOT, env=env)
    print(f'[{label}] {"PASS" if result.returncode == 0 else "FAIL"}: '
          f'{"all files passed" if result.returncode == 0 else "see failing files above"}', flush=True)
    return result.returncode


def verify_prepush_script_verdict_identity():
    """Refuse a gate whose CI and local runners no longer share the verdict."""
    sys.path.insert(0, str(PREPUSH_ROOT / 'tests'))
    sys.path.insert(0, str(PREPUSH_ROOT))
    import test_runner
    from scripts.test import chunked_suite
    if test_runner.runner_script_failed is not chunked_suite.runner_script_failed:
        raise RuntimeError('CI and local script verdict predicates differ')


def prepush_record_missing_leg_progress(label, path, run_id, deadline):
    """Name and record a leg that exited before the runner's first progress write.

    The runner writes the progress file only once its lint and selection gates pass, so a
    missing file is a first-class outcome (early exit or failed interpreter setup), not an
    unexpected error. Recording keeps the shadow summary complete; nothing here may raise.
    """
    from datetime import datetime, timezone
    if __package__:
        from . import shadow_test_selection as shadow
    else:
        import shadow_test_selection as shadow
    detail = f'no leg progress file at {path} (the leg exited before reporting)'
    print(f'[shadow {label}] {detail}', flush=True)
    try:
        shadow.shadow_append_observation(shadow.shadow_state_directory(), {
            'time': datetime.now(timezone.utc).isoformat(), 'run_id': run_id,
            'mode': shadow.SHADOW_DIAGNOSTIC_MODE, 'error': f'{label}: {detail}'},
            deadline=deadline, completed_modes=[label])
    except Exception as error:
        print(f'[shadow {label}] observation unavailable: {type(error).__name__}: {error}', flush=True)


def prepush_observe_results(results, run_id, deadline):
    if __package__:
        from . import shadow_test_selection as shadow
    else:
        import shadow_test_selection as shadow
    for label, path in results:
        try:
            progress = json.loads(path.read_text())
        except FileNotFoundError:
            prepush_record_missing_leg_progress(label, path, run_id, deadline)
            continue
        except Exception as error:
            print(f'[shadow {label}] {type(error).__name__}: {error}', flush=True)
            continue
        try:
            shadow.shadow_observe_leg(label, progress['failing_files'], progress.get('completed', False),
                                      run_id, deadline=deadline)
        except Exception as error:
            print(f'[shadow {label}] {type(error).__name__}: {error}', flush=True)


def prepush_record_observation_timeout(run_id, deadline, completed_modes):
    from datetime import datetime, timezone
    if __package__:
        from . import shadow_test_selection as shadow
    else:
        import shadow_test_selection as shadow
    try:
        shadow.shadow_append_observation(shadow.shadow_state_directory(), {
            'time': datetime.now(timezone.utc).isoformat(), 'run_id': run_id,
            'mode': shadow.SHADOW_DIAGNOSTIC_MODE, 'error': 'shadow observation timed out'},
            deadline=deadline, completed_modes=completed_modes)
    except Exception as error:
        print(f'[shadow] timeout record unavailable: {type(error).__name__}: {error}', flush=True)


def prepush_observation_child(target, arguments, deadline):
    import signal
    import time
    child = os.fork()
    if child == 0:
        try:
            target(*arguments)
        except BaseException as error:
            print(f'[shadow] {type(error).__name__}: {error}', flush=True)
            os._exit(1)
        os._exit(0)
    try:
        while True:
            finished, status = os.waitpid(child, os.WNOHANG)
            if finished:
                child = None
                return os.waitstatus_to_exitcode(status)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(PREPUSH_SHADOW_POLL_SECONDS, remaining))
    finally:
        if child is not None:
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(child, 0)


def prepush_bounded_observation(results, run_id):
    import time
    budget = float(os.environ.get(PREPUSH_SHADOW_BUDGET_ENV, PREPUSH_SHADOW_BUDGET_SECONDS))
    if not 0 < budget < float('inf'):
        raise ValueError('shadow observation budget must be finite and positive')
    deadline = time.monotonic() + budget
    cutoff = deadline - budget * PREPUSH_SHADOW_TIMEOUT_RECORD_FRACTION
    status = prepush_observation_child(prepush_observe_results, (results, run_id, deadline), cutoff)
    if status is None:
        print('shadow observation timed out', flush=True)
        prepush_record_observation_timeout(run_id, deadline, [label for label, _ in results])
    elif status:
        print(f'shadow observation failed: process exit {status}', flush=True)


def prepush_resolve_selection(force_full=False):
    if str(PREPUSH_ROOT) not in sys.path:
        sys.path.insert(0, str(PREPUSH_ROOT))
    from scripts.test.test_selection_plan import get_merge_base_selection
    return get_merge_base_selection(PREPUSH_ROOT, force_full=force_full)


def prepush_parity_main(force_full=False):
    clean_status = 1
    run_id = uuid.uuid4().hex
    results = []
    verify_prepush_script_verdict_identity()
    with TemporaryDirectory() as scratch:
        try:
            selection = prepush_resolve_selection(force_full=force_full)
        except Exception as error:
            selection = {'tests': sorted(path.relative_to(PREPUSH_ROOT).as_posix()
                                         for path in (PREPUSH_ROOT / 'tests').glob('test_*.py')
                                         if path.name != 'test_runner.py'),
                         'full': True, 'reason': f'selection unavailable: {type(error).__name__}: {error}'}
        print(f"[selection] selected {len(selection['tests'])} tests; reason: {selection['reason']}", flush=True)
        if selection.get('gap', selection['full']):
            print('[selection] WARNING: full suite because selection evidence is missing; fix the reason above', flush=True)
        selection_path = Path(scratch) / 'selection.json'
        selection_path.write_text(json.dumps(selection))
        try:
            with TemporaryDirectory() as userbase:
                clean_env = os.environ.copy()
                clean_env[PREPUSH_SELECTION_ENV] = str(selection_path)
                clean_env['SPENDGUARD_TEST_SHADOW_RUN_ID'] = run_id
                clean_env.pop('PYTHONNOUSERSITE', None)
                clean_env['PYTHONUSERBASE'] = userbase
                if not clean_env.get('SPENDGUARD_TEST_SHADOW_DISABLED'):
                    path = Path(scratch) / 'clean.json'
                    clean_env['SPENDGUARD_TEST_SHADOW_RESULT'] = str(path)
                    results.append(('hook-less CI', path))
                clean_python = prepare_prepush_clean_interpreter(clean_env)
                clean_status = run_prepush_suite_leg('hook-less CI', clean_python, clean_env)
        except (OSError, subprocess.CalledProcessError, RuntimeError, ValueError) as error:
            print(f'[hook-less CI] FAIL: {error}', flush=True)
        verdict = int(bool(clean_status))
        print(f'[gate] {"FAIL" if verdict else "PASS"}', flush=True)
        if results:
            try:
                prepush_bounded_observation(results, run_id)
            except BaseException as error:
                print(f'[shadow] observation unavailable: {type(error).__name__}: {error}', flush=True)
        return verdict


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--full', action='store_true', help='force the complete test suite')
    args = parser.parse_args()
    sys.exit(prepush_parity_main(force_full=args.full))
