"""Check leaves tracked and non-ignored files untouched; startup-owned ignored caches are outside this claim."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-regeneration-roundtrip-")
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from test_capability_surface_output_pins import PIN_PATH as SURFACE_PIN_FIXTURE

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
REGISTRY_PATH = Path('src/spendguard/interface/capability_registry_data.jsonl')
COMMAND_PATH = Path('scripts/test/regenerate_capability_reference.py')
PIN_TEST_PATH = Path('tests/test_capability_surface_output_pins.py')
REFERENCE_PATH = Path('docs/CAPABILITY_REFERENCE.md')
SCORECARD_PATH = Path('docs/CAPABILITY_SCORECARD.txt')
EDITABLE_CATALOGUE_PATH = Path('src/spendguard/interface/capability_catalog_editable.sqlite3')
MODE_OPTIONS = {'api_hooked': '--hooked-python', 'api_hookless': '--hookless-python'}
MODE_ENVIRONMENT = {'api_hooked': 'SPENDGUARD_REGEN_HOOKED_PYTHON',
                    'api_hookless': 'SPENDGUARD_REGEN_HOOKLESS_PYTHON'}
DESCRIPTION_SUFFIX = ' (roundtrip regression)'
SNAPSHOT_PROGRAM = '''
import json
import sys
from pathlib import Path
import spendguard
assert Path(spendguard.__file__).resolve().is_relative_to(Path.cwd())
sys.path.insert(0, "tests")
from test_capability_surface_output_pins import collect_capability_surface_output_pins
with open(sys.argv[1], "w", encoding="utf-8") as destination:
    json.dump(collect_capability_surface_output_pins(), destination, ensure_ascii=False, sort_keys=True)
'''


def snapshot_regeneration_outputs(tree, environment, destination):
    subprocess.run([sys.executable, '-c', SNAPSHOT_PROGRAM, str(destination)], cwd=tree,
                   env=environment, check=True, capture_output=True, text=True)
    return json.loads(destination.read_text(encoding='utf-8'))


def copy_regeneration_checkout(tree):
    tracked = subprocess.run(['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard'],
                             cwd=REPOSITORY_ROOT, check=True,
                             capture_output=True).stdout.split(b'\0')
    copied = []
    for encoded in filter(None, tracked):
        relative = Path(os.fsdecode(encoded))
        source = REPOSITORY_ROOT / relative
        if not source.is_file():
            continue
        destination = tree / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        copied.append(encoded)
    subprocess.run(['git', 'init', '-q'], cwd=tree, check=True, capture_output=True)
    subprocess.run(['git', 'add', '-f', '--pathspec-from-file=-', '--pathspec-file-nul'], cwd=tree,
                   input=b'\0'.join(copied) + b'\0', check=True, capture_output=True)



def snapshot_tracked_regeneration_bytes(tree):
    tracked = subprocess.run(['git', 'ls-files', '-z'], cwd=tree, check=True, capture_output=True).stdout
    paths = (tree / os.fsdecode(name) for name in tracked.split(b'\0') if name)
    return {path.relative_to(tree): path.read_bytes() if path.is_file() else None for path in paths}


def snapshot_checkout_bytes(tree):
    names = subprocess.run(['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard'],
                           cwd=tree, check=True, capture_output=True).stdout.split(b'\0')
    paths = (tree / os.fsdecode(name) for name in names if name)
    return {path.relative_to(tree): os.fsencode(os.readlink(path)) if path.is_symlink()
            else path.read_bytes() if path.is_file() else None for path in paths}


def verify_regeneration_roundtrip():
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-regeneration-') as temporary:
        tree = Path(temporary) / 'checkout'
        tree.mkdir()
        copy_regeneration_checkout(tree)
        environment = os.environ.copy()
        inherited = Path(temporary) / 'inherited'
        inherited.mkdir()
        for variable in ('HOME', 'SPENDGUARD_HOME', 'SPENDGUARD_CAPABILITY_CATALOG_DIR'):
            environment[variable] = str(inherited)
        environment['PYTHONPATH'] = str(tree / 'src')
        environment.pop('PYTHONDONTWRITEBYTECODE', None)
        environment.pop('PYTHONPYCACHEPREFIX', None)
        environment['SPENDGUARD_HOME'] = str(Path(temporary) / 'home')
        environment['HOME'] = str(Path(temporary) / 'home')
        environment['SPENDGUARD_CAPABILITY_CATALOG_DIR'] = str(Path(temporary) / 'catalogue')
        for variable in ('TMPDIR', 'PYTHONUSERBASE', 'XDG_CACHE_HOME', 'XDG_CONFIG_HOME'):
            location = Path(temporary) / variable
            location.mkdir()
            environment[variable] = str(location)
        before = snapshot_regeneration_outputs(tree, environment, Path(temporary) / 'before.json')
        registry = tree / REGISTRY_PATH
        rows = registry.read_text(encoding='utf-8').splitlines()
        record = json.loads(rows[0])
        record['description'] += DESCRIPTION_SUFFIX
        rows[0] = json.dumps(record, ensure_ascii=False, separators=(',', ':'))
        registry.write_text('\n'.join(rows) + '\n', encoding='utf-8')
        after = snapshot_regeneration_outputs(tree, environment, Path(temporary) / 'after.json')
        changed = {name for name in before if before[name] != after[name]}
        assert changed, 'registry edit did not affect any surface'
        expected = changed - {'api'}
        if 'api' in changed:
            expected.update({'api_hooked', 'api_hookless'})
        if 'reference' in changed:
            expected.add(str(REFERENCE_PATH))
        if 'scorecard' in changed:
            expected.add(str(SCORECARD_PATH))
        command = [sys.executable, str(tree / COMMAND_PATH)]
        for mode, variable in MODE_ENVIRONMENT.items():
            if os.environ.get(variable):
                command.extend((MODE_OPTIONS[mode], os.environ[variable]))
        current_mode = 'api_hooked' if 'sitecustomize' in sys.modules else 'api_hookless'
        available_modes = {current_mode} | {mode for mode, variable in MODE_ENVIRONMENT.items()
                                           if os.environ.get(variable)}
        print(f'Interpreter modes exercised: {sorted(available_modes)}', flush=True)
        if len(available_modes) == 1:
            expected.discard(({'api_hooked', 'api_hookless'} - available_modes).pop())
        for cache in tree.rglob('__pycache__'):
            shutil.rmtree(cache)
        status_command = ['git', 'status', '--porcelain=v1', '--untracked-files=all', '-z']
        outputs = (REFERENCE_PATH, SCORECARD_PATH, EDITABLE_CATALOGUE_PATH,
                   SURFACE_PIN_FIXTURE.relative_to(REPOSITORY_ROOT))
        tracked_before = snapshot_tracked_regeneration_bytes(tree)
        status_before = subprocess.run(status_command, cwd=tree, check=True, capture_output=True).stdout
        bytes_before = {path: (tree / path).read_bytes() if (tree / path).is_file() else None for path in outputs}
        checked = subprocess.run([*command, '--check'], cwd=tree, env=environment,
                                 capture_output=True, text=True)
        actual = {line.removeprefix('stale: ') for line in checked.stdout.splitlines()
                  if line.startswith('stale: ')}
        assert checked.returncode != 0 and actual == expected, (checked.returncode, actual, expected, checked.stderr)
        status_after = subprocess.run(status_command, cwd=tree, check=True, capture_output=True).stdout
        bytes_after = {path: (tree / path).read_bytes() if (tree / path).is_file() else None for path in outputs}
        assert (status_before, bytes_before, tracked_before) == (
            status_after, bytes_after, snapshot_tracked_regeneration_bytes(tree)), 'check mode wrote files'
        pin = tree / SURFACE_PIN_FIXTURE.relative_to(REPOSITORY_ROOT)
        for broken in (None, '{malformed'):
            if broken is None:
                pin.unlink()
            else:
                pin.write_text(broken, encoding='utf-8')
            result = subprocess.run([*command, '--check'], cwd=tree, env=environment, capture_output=True, text=True)
            assert result.returncode != 0 and f'stale: {pin.relative_to(tree)}' in result.stdout, result.stderr
            rebuilt = subprocess.run(command, cwd=tree, env=environment, capture_output=True, text=True)
            if len(available_modes) == 1:
                assert rebuilt.returncode != 0 and 'cannot rebuild unavailable interpreter pins' in rebuilt.stderr
                shutil.copy2(SURFACE_PIN_FIXTURE, pin)
            else:
                assert rebuilt.returncode == 0, rebuilt.stderr
        subprocess.run(command, cwd=tree, env=environment, check=True, capture_output=True, text=True)
        subprocess.run([sys.executable, str(tree / PIN_TEST_PATH)], cwd=tree, env=environment,
                       check=True, capture_output=True, text=True)
        for mode, variable in MODE_ENVIRONMENT.items():
            if os.environ.get(variable):
                subprocess.run([os.environ[variable], str(tree / PIN_TEST_PATH)], cwd=tree, env=environment,
                               check=True, capture_output=True, text=True)
        assert subprocess.run([*command, '--check'], cwd=tree, env=environment,
                              capture_output=True, text=True).returncode == 0
        files_before = snapshot_checkout_bytes(tree)
        outputs_before = {path: (tree / path).read_bytes() if (tree / path).is_file() else None for path in outputs}
        subprocess.run(command, cwd=tree, env=environment, check=True, capture_output=True, text=True)
        files_after = snapshot_checkout_bytes(tree)
        outputs_after = {path: (tree / path).read_bytes() if (tree / path).is_file() else None for path in outputs}
        assert (files_before, outputs_before) == (files_after, outputs_after), 'second regeneration changed files'
        assert not any(inherited.iterdir()), 'used an inherited location'
        print(f'Temporary tree cleaned: {len(files_after)} files, {sum(map(len, files_after.values()))} bytes')
    print('Capability regeneration roundtrip: PASS')


if __name__ == '__main__':
    verify_regeneration_roundtrip()
