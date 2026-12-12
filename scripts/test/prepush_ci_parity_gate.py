#!/usr/bin/env python3
"""Run the shared suite in clean CI-like and normal development interpreters."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid
from tempfile import TemporaryDirectory

PREPUSH_ROOT = Path(__file__).resolve().parents[2]
PREPUSH_CACHE = PREPUSH_ROOT / '.venv.prepush-ci'
PREPUSH_STAMP = PREPUSH_CACHE / '.dependency-fingerprint'
PREPUSH_DEPENDENCY_INPUTS = ('pyproject.toml', 'uv.lock', 'requirements.lock', '.github/workflows/ci.yml')
PREPUSH_CI_EXTRAS = '.[openai,anthropic,otel,chat,dev]'
PREPUSH_PYDANTIC_FLOOR = 'pydantic>=2'
PREPUSH_RUNNER = PREPUSH_ROOT / 'scripts' / 'test' / 'chunked_suite.py'
PREPUSH_NORMAL_PYTHON = PREPUSH_ROOT / '.venv.nosync' / 'bin' / 'python'
PREPUSH_HOOK_NAMES = ('sitecustomize.py', 'usercustomize.py')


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


def prepare_prepush_clean_interpreter(env):
    fingerprint = prepush_dependency_fingerprint(PREPUSH_ROOT)
    python = PREPUSH_CACHE / 'bin' / 'python'
    if not python.exists() or not PREPUSH_STAMP.exists() or PREPUSH_STAMP.read_text() != fingerprint:
        if PREPUSH_CACHE.exists():
            shutil.rmtree(PREPUSH_CACHE)
        subprocess.run([sys.executable, '-m', 'venv', str(PREPUSH_CACHE)], env=env, check=True)
        subprocess.run([str(python), '-m', 'pip', 'install', '-e', PREPUSH_CI_EXTRAS,
                        PREPUSH_PYDANTIC_FLOOR], cwd=PREPUSH_ROOT, env=env, check=True)
        PREPUSH_STAMP.write_text(fingerprint)
    verify_prepush_hook_absence(python, env)
    return python


def run_prepush_suite_leg(label, python, env):
    print(f'[{label}] starting', flush=True)
    shadow_path = None
    shadow_error = None
    shadow_enabled = not env.get('SPENDGUARD_TEST_SHADOW_DISABLED')
    child_env = env.copy()
    if shadow_enabled:
        try:
            if __package__:
                from . import shadow_test_selection as shadow
            else:
                import shadow_test_selection as shadow
            state = shadow.shadow_state_directory()
            state.mkdir(parents=True, exist_ok=True)
            shadow_path = state / (uuid.uuid4().hex + '.result.json')
            child_env['SPENDGUARD_TEST_SHADOW_RESULT'] = str(shadow_path)
        except Exception as error:
            shadow_error = error
    result = subprocess.run([str(python), str(PREPUSH_RUNNER)], cwd=PREPUSH_ROOT, env=child_env)
    print(f'[{label}] {"PASS" if result.returncode == 0 else "FAIL"}: '
          f'{"all files passed" if result.returncode == 0 else "see failing files above"}', flush=True)
    if shadow_enabled:
        try:
            if shadow_error:
                raise shadow_error
            if shadow_path is None or not shadow_path.is_file():
                raise RuntimeError('suite result unavailable')
            failing = json.loads(shadow_path.read_text())['failing_files']
            shadow.shadow_observe_leg(label, failing)
        except Exception as error:
            detail = f'{type(error).__name__}: {error}'
            try:
                shadow.shadow_append_observation(shadow.shadow_state_directory(), {
                    'time': __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat(),
                    'mode': label, 'error': f'{type(error).__name__}: {error}'})
            except Exception as log_error:
                detail += f'; log unavailable: {type(log_error).__name__}: {log_error}'
            print(f'[shadow {label}] {detail}', flush=True)
        finally:
            if shadow_path is not None:
                try:
                    shadow_path.unlink(missing_ok=True)
                except OSError:
                    pass
    return result.returncode


def prepush_parity_main():
    clean_status = 1
    try:
        with TemporaryDirectory() as userbase:
            clean_env = os.environ.copy()
            clean_env.pop('PYTHONNOUSERSITE', None)
            clean_env['PYTHONUSERBASE'] = userbase
            clean_python = prepare_prepush_clean_interpreter(clean_env)
            clean_status = run_prepush_suite_leg('hook-less CI', clean_python, clean_env)
    except (OSError, subprocess.CalledProcessError, RuntimeError, ValueError) as error:
        print(f'[hook-less CI] FAIL: {error}', flush=True)
    try:
        normal_status = run_prepush_suite_leg('hooked development', PREPUSH_NORMAL_PYTHON, os.environ.copy())
    except OSError as error:
        print(f'[hooked development] FAIL: {error}', flush=True)
        normal_status = 1
    return int(bool(clean_status or normal_status))


if __name__ == '__main__':
    argparse.ArgumentParser(description=__doc__).parse_args()
    sys.exit(prepush_parity_main())
