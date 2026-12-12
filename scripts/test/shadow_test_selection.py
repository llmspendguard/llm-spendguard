"""Measure dependency-map selections without affecting test execution.

The recorder cannot distinguish data opens from import opens. For changed
module-execution units (including non-Python files), the narrow policy treats
recorded opens as selection evidence, tending to select more tests.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import statistics
import subprocess
import time
import uuid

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
SHADOW_MODES = ('hook-less CI', 'hooked development')
SHADOW_MAP_TEMPLATE = '{commit}-{mode}.json'
SHADOW_POLICIES = ('conservative', 'narrow')


def shadow_state_directory():
    return Path(os.environ.get(SHADOW_STATE_ENV) or user_state_path('spendguard') / SHADOW_DIRECTORY_NAME)


def shadow_policy_selection(dependency_map, suite, old_tree, new_tree, changed_paths):
    suite = set(suite)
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
    output = shadow_git('diff', '--name-only', '-z', '--no-renames', commit, head).stdout
    paths = {os.fsdecode(item) for item in output.split(b'\0') if item}
    trees = []
    for revision in (commit, head):
        tree = {}
        for path in paths:
            if not path.endswith('.py'):
                continue
            result = shadow_git('show', f'{revision}:{path}', check=False)
            if result.returncode == 0:
                tree[path] = result.stdout.decode('utf-8', errors='surrogateescape')
            elif b'does not exist' not in result.stderr and b'exists on disk' not in result.stderr:
                raise RuntimeError(result.stderr.decode(errors='replace'))
        trees.append(tree)
    return paths, *trees


def shadow_append_observation(state, record):
    import fcntl
    state.mkdir(parents=True, exist_ok=True)
    with (state / SHADOW_LOG_NAME).open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps(record, sort_keys=True) + '\n')
        stream.flush()
        fcntl.flock(stream, fcntl.LOCK_UN)


def shadow_observe_leg(mode, failing_files):
    """Contain every measurement failure at the gate boundary."""
    started = time.perf_counter()
    state = shadow_state_directory()
    record = {'time': datetime.now(timezone.utc).isoformat(), 'mode': mode,
              'head': None, 'map_commit': None, 'failing_files': sorted(failing_files)}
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
                changed, old, new = shadow_changed_trees(entry['commit'], head)
                record['commits_between'] = int(shadow_git('rev-list', '--count', f"{entry['commit']}..{head}").stdout)
            else:
                record['commits_between'] = None
        else:
            record['commits_between'] = None
        try:
            selection = shadow_policy_selection(dependency_map, suite, old, new, changed)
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
        shadow_append_observation(state, record)
    except Exception as error:
        record['log_error'] = f'{type(error).__name__}: {error}'
    detail = record.get('error') or record.get('log_error') or record.get('reason') or str(record['selected'])
    print(f'[shadow {mode}] {detail}', flush=True)


def shadow_prune_maps(state, entries, retention):
    if retention < 1:
        raise ValueError('retention must be positive')
    keep = set()
    for mode in SHADOW_MODES:
        matching = [index for index, entry in enumerate(entries) if entry['mode'] == mode]
        keep.update(matching[-retention:])
    kept = [entry for index, entry in enumerate(entries) if index in keep]
    removed = [entry for index, entry in enumerate(entries) if index not in keep]
    (state / SHADOW_MANIFEST_NAME).write_text(json.dumps({'maps': kept}, indent=2) + '\n')
    for entry in removed:
        if entry['file'] not in {item['file'] for item in kept}:
            (state / entry['file']).unlink(missing_ok=True)
    return kept


def shadow_record_both_modes():
    if shadow_git('status', '--porcelain').stdout:
        raise RuntimeError('recording requires a clean tree')
    from tempfile import TemporaryDirectory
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
    with TemporaryDirectory(dir=state) as scratch:
        for mode in SHADOW_MODES:
            filename = SHADOW_MAP_TEMPLATE.format(commit=head, mode=mode.replace(' ', '-'))
            path = state / filename
            staging = state / (uuid.uuid4().hex + '.recording.json')
            env = os.environ.copy()
            env['TMPDIR'] = scratch
            env['SPENDGUARD_TEST_SHADOW_DISABLED'] = '1'
            env['SPENDGUARD_TEST_DEPENDENCY_MAP'] = str(staging)
            if mode == SHADOW_MODES[0]:
                env.pop('PYTHONNOUSERSITE', None)
                env['PYTHONUSERBASE'] = scratch
                python = gate.prepare_prepush_clean_interpreter(env)
            else:
                python = gate.PREPUSH_NORMAL_PYTHON
            try:
                if gate.run_prepush_suite_leg(mode, python, env):
                    raise RuntimeError(f'{mode} recording failed')
                payload = json.loads(staging.read_text())
                if payload.get('dirty') or payload.get('commit') != head:
                    raise RuntimeError(f'{mode} recording does not match clean HEAD')
                os.replace(staging, path)
            finally:
                staging.unlink(missing_ok=True)
            entries = [entry for entry in entries if (entry['commit'], entry['mode']) != (head, mode)]
            entries.append({'commit': head, 'mode': mode, 'file': filename,
                            'recorded_at': datetime.now(timezone.utc).isoformat()})
            entries = shadow_prune_maps(state, entries, retention)
            print(f'{mode}: {path}', flush=True)


def shadow_print_summary():
    state = shadow_state_directory()
    try:
        with (state / SHADOW_LOG_NAME).open() as stream:
            records = [json.loads(line) for line in stream]
    except FileNotFoundError:
        records = []
    print('Narrow share: recorded data and import opens of changed module-execution units select more tests.')
    for policy in SHADOW_POLICIES:
        measured = [record for record in records if 'selected' in record and record['suite_size']]
        shares = [record['selected'][policy] / record['suite_size'] for record in measured]
        heads = {record['head'] for record in records if record.get('head')}
        print(f'{policy}: {len(heads)} pushes, {len(records)} legs; '
              + (f'share per measured leg mean {statistics.mean(shares):.1%}, median {statistics.median(shares):.1%}'
                 if shares else 'no measured leg shares'))
        for head in sorted(heads):
            modes = [record['mode'] for record in records if record.get('head') == head]
            print(f"  push {head}: {len(modes)} legs ({', '.join(modes)})")
        forced = {record['head'] for record in records if record.get('reason') and record.get('head')}
        print(f'  forced whole suite: {len(forced)} pushes')
        for record in records:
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
