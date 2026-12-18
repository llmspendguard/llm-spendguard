"""Measure dependency-map selections without affecting test execution.

The recorder cannot distinguish data opens from import opens. For changed
module-execution units (including non-Python files), the narrow policy treats
recorded opens as selection evidence, tending to select more tests.
Narrow can miss tests depending on import-time behaviour or module-level values
when they only imported a file; conservative includes those tests.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import statistics
import subprocess
import time
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from platformdirs import user_state_path

if __package__:
    from . import test_dependency_map_reader as reader
else:
    import test_dependency_map_reader as reader

SHADOW_ROOT = Path(__file__).resolve().parents[2]
SHADOW_STATE_ENV = 'SPENDGUARD_TEST_SHADOW_STATE'
SHADOW_RETENTION_ENV = 'SPENDGUARD_TEST_SHADOW_RETENTION'
SHADOW_RETENTION_DEFAULT = 6
SHADOW_DIRECTORY_NAME = 'test-selection-shadow'
SHADOW_TEST_DIRECTORY = 'tests'
SHADOW_TEST_GLOB = 'test_*.py'
SHADOW_RUNNER_FILENAME = 'test_runner.py'
SHADOW_CHAOS_DIRECTORY = 'chaos'
SHADOW_MANIFEST_NAME = 'manifest.json'
SHADOW_LOG_NAME = 'observations.jsonl'
SHADOW_TIMEOUT_RECORD_GLOB = 'observations.jsonl.*.timeout'
SHADOW_LOG_LOCK_NAME = 'observations.lock'
SHADOW_DIAGNOSTIC_MODE = 'observation'
SHADOW_MODES = ('hook-less CI', 'hooked development')
SHADOW_MAP_TEMPLATE = '{commit}-{mode}.json'
SHADOW_LOCK_RETRY_SECONDS = 0.01
SHADOW_POLICIES = ('conservative', 'narrow')
SHADOW_FAILED_RECORDING_REASON = 'failed during recording'


def shadow_state_directory():
    return Path(os.environ.get(SHADOW_STATE_ENV) or user_state_path('spendguard') / SHADOW_DIRECTORY_NAME)


def shadow_policy_selection(dependency_map, suite, old_tree, new_tree, changed_paths, statuses=()):
    suite = set(suite)
    unsafe = [status for status in statuses if status not in ('A', 'M')]
    if unsafe:
        return {'conservative': suite, 'narrow': suite, 'incomplete': set(), 'new': set(),
                'reason': 'unsupported change status: ' + ', '.join(unsafe)}
    if dependency_map is None:
        return {'conservative': suite, 'narrow': suite, 'incomplete': set(), 'new': suite, 'reason': 'no usable map (no map for an ancestor of HEAD)'}
    records = dependency_map['tests']
    selected, incomplete, unobserved, unparseable = reader.function_change_evidence(
        dependency_map, old_tree, new_tree, changed_paths)
    new = suite - records.keys()
    mandatory = (set(incomplete) | new | (suite & set(changed_paths))) & suite
    reason = None
    if unparseable:
        reason = 'unparseable: ' + ', '.join(unparseable)
    elif unobserved:
        reason = 'unobserved: ' + ', '.join(sorted(unobserved))
    if reason:
        return {'conservative': suite, 'narrow': suite, 'incomplete': incomplete & suite, 'new': new, 'reason': reason}
    conservative = (selected | mandatory) & suite
    narrow = set(mandatory)
    changed_units = set()
    for path in changed_paths:
        if path.endswith('.py'):
            changed_units.update((path, unit) for unit in reader._changed_line_units(
                old_tree.get(path, ''), new_tree.get(path, '')))
        else:
            changed_units.add((path, reader.MODULE_EXECUTION_UNIT))
    for test, record in records.items():
        for path, unit in changed_units:
            units = record.get('units', {}).get(path, [])
            if (unit != reader.MODULE_EXECUTION_UNIT and unit in units or
                    unit == reader.MODULE_EXECUTION_UNIT and
                    (any(item != reader.MODULE_EXECUTION_UNIT for item in units) or
                     path in record.get('opened_paths', []))):
                narrow.add(test)
    return {'conservative': conservative, 'narrow': narrow & suite,
            'incomplete': incomplete & suite, 'new': new, 'reason': None}


def shadow_git(*arguments, check=True):
    return subprocess.run(['git', *arguments], cwd=SHADOW_ROOT, check=check,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def shadow_manifest_entries(state):
    try:
        return json.loads((state / SHADOW_MANIFEST_NAME).read_text())['maps']
    except FileNotFoundError:
        return []


def shadow_ancestor_map(state, mode, head):
    for entry in reversed(shadow_manifest_entries(state)):
        if entry['mode'] != mode:
            continue
        result = shadow_git('merge-base', '--is-ancestor', entry['commit'], head, check=False)
        if result.returncode == 0 and (state / entry['file']).is_file():
            return entry
        if result.returncode not in (0, 1):
            raise RuntimeError(result.stderr.decode(errors='replace'))
    return None


def shadow_changed_trees(commit, head):
    del head  # Both legs execute the current working tree, not HEAD.
    items = iter(shadow_git('diff', '--name-status', '-z', '--find-renames', commit, '--').stdout.split(b'\0'))
    paths, statuses = set(), []
    for item in items:
        if not item:
            continue
        status = os.fsdecode(item)
        statuses.append(status)
        paths.add(os.fsdecode(next(items)))
        if status[0] in ('R', 'C'):
            paths.add(os.fsdecode(next(items)))
    untracked = shadow_git('ls-files', '--others', '--exclude-standard', '-z').stdout
    paths.update(os.fsdecode(item) for item in untracked.split(b'\0') if item)
    old, new = {}, {}
    for path in paths:
        if not path.endswith('.py'):
            continue
        result = shadow_git('show', f'{commit}:{path}', check=False)
        if result.returncode == 0:
            old[path] = result.stdout.decode('utf-8', errors='surrogateescape')
        elif b'does not exist' not in result.stderr and b'exists on disk' not in result.stderr:
            raise RuntimeError(result.stderr.decode(errors='replace'))
        target = SHADOW_ROOT / path
        if target.is_file():
            new[path] = target.read_bytes().decode('utf-8', errors='surrogateescape')
    return paths, old, new, statuses


def shadow_append_observation(state, record, deadline=None, completed_modes=None):
    import fcntl
    state.mkdir(parents=True, exist_ok=True)
    with (state / SHADOW_LOG_LOCK_NAME).open('a+b', buffering=0) as stream:
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if deadline is None:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if completed_modes is not None:
                        sibling = state / f'{SHADOW_LOG_NAME}.{uuid4().hex}.timeout'
                        shadow_atomic_publish(sibling, (json.dumps(record, sort_keys=True) + '\n').encode())
                        return
                    raise TimeoutError('shadow observation timed out')
                time.sleep(min(SHADOW_LOCK_RETRY_SECONDS, remaining))
        log = state / SHADOW_LOG_NAME
        try:
            previous = log.read_bytes()
        except FileNotFoundError:
            previous = b''
        if completed_modes:
            records = [json.loads(line) for line in previous.splitlines() if line.strip()]
            same_run = [item for item in records if item.get('run_id') == record['run_id']]
            if (any(item.get('mode') == SHADOW_DIAGNOSTIC_MODE and item.get('error') == record['error']
                    for item in same_run) or
                    set(completed_modes) <= {item.get('mode') for item in same_run}):
                return
        prefix = b'\n' if previous and not previous.endswith(b'\n') else b''
        payload = previous + prefix + (json.dumps(record, sort_keys=True) + '\n').encode()
        shadow_atomic_publish(log, payload)
        fcntl.flock(stream, fcntl.LOCK_UN)


def shadow_observe_leg(mode, failing_files, completed=False, run_id=None, deadline=None):
    """Contain every measurement failure at the gate boundary."""
    started = time.perf_counter()
    state = shadow_state_directory()
    record = {'time': datetime.now(timezone.utc).isoformat(), 'mode': mode,
              'head': None, 'map_commit': None, 'failing_files': sorted(failing_files), 'completed': completed,
              'run_id': run_id}
    try:
        head = shadow_git('rev-parse', 'HEAD').stdout.decode().strip()
        record['head'] = head
        suite = {path.relative_to(SHADOW_ROOT).as_posix() for path in (SHADOW_ROOT / SHADOW_TEST_DIRECTORY).glob(SHADOW_TEST_GLOB)
                 if path.name != SHADOW_RUNNER_FILENAME}
        # The chaos stage is part of the leg and has no per-file recorder evidence.
        suite.add((Path(SHADOW_TEST_DIRECTORY) / SHADOW_CHAOS_DIRECTORY).as_posix())
        try:
            entry = shadow_ancestor_map(state, mode, head)
        except (OSError, ValueError, KeyError, TypeError) as error:
            entry = None
            record['map_error'] = f'{type(error).__name__}: {error}'
        dependency_map = None
        changed, old, new = set(), {}, {}
        if entry:
            try:
                dependency_map = json.loads((state / entry['file']).read_text())
                if dependency_map.get('dirty') or dependency_map.get('commit') != entry['commit']:
                    raise ValueError('map manifest and recording disagree')
                if not isinstance(dependency_map.get('tests'), dict):
                    raise ValueError('invalid map tests')
            except (OSError, UnicodeError, ValueError, TypeError, AttributeError) as error:
                dependency_map = None
                record['map_error'] = f'{type(error).__name__}: {error}'
            if dependency_map is not None:
                record['map_commit'] = entry['commit']
                changed, old, new, statuses = shadow_changed_trees(entry['commit'], head)
                record['commits_between'] = int(shadow_git('rev-list', '--count', f"{entry['commit']}..{head}").stdout)
            else:
                record['commits_between'] = None
        else:
            record['commits_between'] = None
        try:
            selection = shadow_policy_selection(dependency_map, suite, old, new, changed,
                                                statuses if entry and dependency_map is not None else ())
        except (KeyError, TypeError, ValueError, UnicodeError) as error:
            selection = shadow_policy_selection(None, suite, {}, {}, set())
            record['map_error'] = f'{type(error).__name__}: {error}'
        if record.get('map_error'):
            selection['reason'] += ': ' + record['map_error']
        record.update(suite_size=len(suite), incomplete=len(selection['incomplete']), new=len(selection['new']),
                      reason=selection['reason'], selected={p: len(selection[p]) for p in SHADOW_POLICIES},
                      misses={p: sorted(set(failing_files) - selection[p]) for p in SHADOW_POLICIES})
    except Exception as error:
        record['error'] = f'{type(error).__name__}: {error}'
    record['seconds'] = time.perf_counter() - started
    try:
        shadow_append_observation(state, record, deadline=deadline)
    except Exception as error:
        record['log_error'] = f'{type(error).__name__}: {error}'
    detail = record.get('error') or record.get('log_error') or record.get('reason') or str(record['selected'])
    print(f'[shadow {mode}] {detail}', flush=True)


def shadow_atomic_publish(path, content):
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def shadow_prune_maps(state, entries, retention):
    if retention < 1:
        raise ValueError('retention must be positive')
    keep = set()
    for mode in SHADOW_MODES:
        matching = [index for index, entry in enumerate(entries) if entry['mode'] == mode]
        keep.update(matching[-retention:])
    kept = [entry for index, entry in enumerate(entries) if index in keep]
    removed = [entry for index, entry in enumerate(entries) if index not in keep]
    shadow_atomic_publish(state / SHADOW_MANIFEST_NAME, (json.dumps({'maps': kept}, indent=2) + '\n').encode())
    for entry in removed:
        if entry['file'] not in {item['file'] for item in kept}:
            (state / entry['file']).unlink(missing_ok=True)
    return kept


def shadow_record_both_modes():
    if shadow_git('status', '--porcelain').stdout:
        raise RuntimeError('recording requires a clean tree')
    if __package__:
        from . import prepush_ci_parity_gate as gate
    else:
        import prepush_ci_parity_gate as gate
    state = shadow_state_directory()
    state.mkdir(parents=True, exist_ok=True)
    head = shadow_git('rev-parse', 'HEAD').stdout.decode().strip()
    entries = shadow_manifest_entries(state)
    retention = int(os.environ.get(SHADOW_RETENTION_ENV, SHADOW_RETENTION_DEFAULT))
    if retention < 1:
        raise ValueError('retention must be positive')
    errors = []
    with TemporaryDirectory() as scratch, TemporaryDirectory() as userbase:
        for mode in SHADOW_MODES:
            filename = SHADOW_MAP_TEMPLATE.format(commit=head, mode=mode.replace(' ', '-'))
            path = state / filename
            staging = Path(scratch) / filename
            progress_path = Path(scratch) / (filename + '.progress')
            env = os.environ.copy()
            env['SPENDGUARD_TEST_SHADOW_DISABLED'] = '1'
            env['SPENDGUARD_TEST_DEPENDENCY_MAP'] = str(staging)
            env['SPENDGUARD_TEST_SHADOW_RESULT'] = str(progress_path)
            try:
                if mode == SHADOW_MODES[0]:
                    env.pop('PYTHONNOUSERSITE', None)
                    env['PYTHONUSERBASE'] = userbase
                    python = gate.prepare_prepush_clean_interpreter(env)
                else:
                    python = gate.prepare_prepush_armed_development_interpreter()
                status = gate.run_prepush_suite_leg(mode, python, env)
                progress = json.loads(progress_path.read_text())
                failed = progress['failing_files']
                if (progress.get('completed') is not True or progress.get('recording_completed') is not True
                        or not isinstance(failed, list) or not all(isinstance(item, str) for item in failed)
                        or status != int(bool(failed))):
                    raise RuntimeError('did not run to completion')
                payload = json.loads(staging.read_text())
                if payload.get('dirty') or payload.get('commit') != head:
                    raise RuntimeError(f'{mode} recording does not match clean HEAD')
                records = payload['tests']
                for test in failed:
                    record = records.setdefault(test, {'paths': [], 'opened_paths': [], 'units': {}})
                    record['complete'] = False
                    record.setdefault('reasons', []).append(SHADOW_FAILED_RECORDING_REASON)
                shadow_atomic_publish(path, (json.dumps(payload, sort_keys=True) + '\n').encode())
                entries = [entry for entry in entries if (entry['commit'], entry['mode']) != (head, mode)]
                entries.append({'commit': head, 'mode': mode, 'file': filename,
                                'recorded_at': datetime.now(timezone.utc).isoformat(),
                                'failed_file_count': len(failed), 'failing_files': sorted(failed)})
                entries = shadow_prune_maps(state, entries, retention)
                print(f'{mode}: {path}', flush=True)
                if failed:
                    print(f'{mode}: {len(failed)} tests marked incomplete: {", ".join(sorted(failed))}', flush=True)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
                errors.append(f'{mode} did not run to completion: {error}')
            finally:
                staging.unlink(missing_ok=True)
                progress_path.unlink(missing_ok=True)
    if errors:
        raise RuntimeError('; '.join(errors))


def shadow_valid_observation_record(record):
    if not isinstance(record, dict) or not isinstance(record.get('mode'), str):
        return False
    if any(record.get(key) is not None and not isinstance(record[key], str) for key in ('run_id', 'head')):
        return False
    if 'selected' in record:
        selected = record['selected']
        if (not isinstance(selected, dict) or not isinstance(record.get('suite_size'), (int, float))
                or any(not isinstance(selected.get(policy), (int, float)) for policy in SHADOW_POLICIES)):
            return False
    misses = record.get('misses', {})
    return isinstance(misses, dict) and all(
        isinstance(misses.get(policy, []), list) and all(isinstance(path, str) for path in misses.get(policy, []))
        for policy in SHADOW_POLICIES)


def shadow_print_summary():
    state = shadow_state_directory()
    records, unreadable, diagnostics = [], [], []
    for source in [state / SHADOW_LOG_NAME, *state.glob(SHADOW_TIMEOUT_RECORD_GLOB)]:
        try:
            stream = source.open(errors='replace')
        except FileNotFoundError:
            continue
        with stream:
            for number, line in enumerate(stream, 1):
                try:
                    record = json.loads(line)
                    if not shadow_valid_observation_record(record):
                        raise ValueError('invalid observation record')
                    if record.get('mode') == SHADOW_DIAGNOSTIC_MODE and record.get('error'):
                        diagnostics.append(record)
                    else:
                        records.append(record)
                except (ValueError, TypeError):
                    unreadable.append(str(number) if source.name == SHADOW_LOG_NAME else f'{source.name}:{number}')
    print('Narrow share: recorded data and import opens of changed module-execution units select more tests.')
    print('Narrow can miss tests depending only on import-time behaviour or module-level values; conservative cannot.')
    if unreadable:
        print(f'{len(unreadable)} unreadable records at lines: ' + ', '.join(unreadable))
    for diagnostic in diagnostics:
        print(f"  observation {diagnostic.get('run_id')}: {diagnostic['error']}")
    for policy in SHADOW_POLICIES:
        measured = [record for record in records if 'selected' in record and record['suite_size']]
        shares = [record['selected'][policy] / record['suite_size'] for record in measured]
        runs = {record['run_id'] for record in records if record.get('run_id')}
        print(f'{policy}: {len(runs)} pushes, {len(records)} legs; '
              + (f'share per measured leg mean {statistics.mean(shares):.1%}, median {statistics.median(shares):.1%}'
                 if shares else 'no measured leg shares'))
        for run_id in sorted(runs):
            modes = [record['mode'] for record in records if record.get('run_id') == run_id]
            print(f"  push {run_id}: {len(modes)} legs ({', '.join(modes)})")
        forced = {record['run_id'] for record in records if record.get('reason') and record.get('run_id')}
        print(f'  forced whole suite: {len(forced)} pushes')
        for record in records:
            if not record.get('completed', False):
                print(f"  incomplete leg {record.get('head')} {record.get('mode')}: failures known so far")
            if record.get('reason'):
                print(f"  forced {record.get('head')} {record['mode']}: {record['reason']}")
            if record.get('error') or record.get('log_error'):
                print(f"  error {record.get('head')} {record['mode']}: {record.get('error') or record.get('log_error')}")
            for path in record.get('misses', {}).get(policy, []):
                print(f"  MISS {record.get('head')} {record['mode']} {path}")


def shadow_command_main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('record', 'summary'))
    args = parser.parse_args()
    if args.command == 'record':
        shadow_record_both_modes()
    else:
        shadow_print_summary()


if __name__ == '__main__':
    shadow_command_main()
