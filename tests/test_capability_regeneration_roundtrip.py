"""A registry edit can be checked and regenerated without touching the checkout."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
REGISTRY_PATH = Path('src/spendguard/interface/capability_registry_data.jsonl')
COMMAND_PATH = Path('scripts/test/regenerate_capability_reference.py')
PIN_TEST_PATH = Path('tests/test_capability_surface_output_pins.py')
REFERENCE_PATH = Path('docs/CAPABILITY_REFERENCE.md')
SCORECARD_PATH = Path('docs/CAPABILITY_SCORECARD.txt')
VENV_PATHS = ('.venv.nosync', '.venv.prepush-ci')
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
HOOK_SOURCE = 'import spendguard\nspendguard.install()\n'


def snapshot_regeneration_outputs(tree, environment, destination):
    subprocess.run([str(tree / VENV_PATHS[0] / 'bin/python'), '-c', SNAPSHOT_PROGRAM, str(destination)], cwd=tree,
                   env=environment, check=True, capture_output=True, text=True)
    return json.loads(destination.read_text(encoding='utf-8'))


def copy_regeneration_checkout(tree):
    tracked = subprocess.run(['git', 'ls-files', '-z'], cwd=REPOSITORY_ROOT, check=True,
                             capture_output=True).stdout.split(b'\0')
    for encoded in filter(None, tracked):
        relative = Path(os.fsdecode(encoded))
        source = REPOSITORY_ROOT / relative
        if not source.is_file():
            continue
        destination = tree / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    hook = tree / 'temporary_gate_hook'
    hook.mkdir()
    (hook / 'sitecustomize.py').write_text(HOOK_SOURCE, encoding='utf-8')
    for index, venv in enumerate(VENV_PATHS):
        wrapper = tree / venv / 'bin/python'
        wrapper.parent.mkdir(parents=True)
        paths = [tree / 'src']
        if index == 0:
            paths.insert(0, hook)
        python_path = os.pathsep.join(map(str, paths))
        interpreter = REPOSITORY_ROOT / venv / 'bin/python'
        wrapper.write_text('#!/bin/sh\nexport PYTHONPATH=' + shlex.quote(python_path)
                           + '\nexec ' + shlex.quote(str(interpreter)) + ' "$@"\n', encoding='utf-8')
        wrapper.chmod(0o755)


def snapshot_checkout_bytes(tree):
    return {path.relative_to(tree): path.read_bytes() for path in tree.rglob('*')
            if path.is_file() and not path.is_symlink()}


def verify_regeneration_roundtrip():
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-regeneration-') as temporary:
        tree = Path(temporary) / 'checkout'
        tree.mkdir()
        copy_regeneration_checkout(tree)
        environment = os.environ.copy()
        environment['PYTHONPATH'] = str(tree / 'src')
        environment['PYTHONDONTWRITEBYTECODE'] = '1'
        environment['SPENDGUARD_HOME'] = str(Path(temporary) / 'home')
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
        command = [str(tree / VENV_PATHS[0] / 'bin/python'), str(tree / COMMAND_PATH),
                   '--hooked-python', str(tree / VENV_PATHS[0] / 'bin/python'),
                   '--hookless-python', str(tree / VENV_PATHS[1] / 'bin/python')]
        files_before_check = snapshot_checkout_bytes(tree)
        checked = subprocess.run([*command, '--check'], cwd=tree, env=environment,
                                 capture_output=True, text=True)
        actual = {line.removeprefix('stale: ') for line in checked.stdout.splitlines()
                  if line.startswith('stale: ')}
        assert checked.returncode != 0 and actual == expected, (checked.returncode, actual, expected, checked.stderr)
        assert snapshot_checkout_bytes(tree) == files_before_check, 'check mode wrote files'
        subprocess.run(command, cwd=tree, env=environment, check=True, capture_output=True, text=True)
        subprocess.run([str(tree / VENV_PATHS[0] / 'bin/python'), str(tree / PIN_TEST_PATH)], cwd=tree, env=environment,
                       check=True, capture_output=True, text=True)
        hookless_environment = environment.copy()
        hookless_environment.pop('PYTHONNOUSERSITE', None)
        hookless_environment['PYTHONUSERBASE'] = str(Path(temporary) / 'userbase')
        subprocess.run([str(tree / VENV_PATHS[1] / 'bin/python'), str(tree / PIN_TEST_PATH)],
                       cwd=tree, env=hookless_environment, check=True, capture_output=True, text=True)
        assert subprocess.run([*command, '--check'], cwd=tree, env=environment,
                              capture_output=True, text=True).returncode == 0
        files_before = snapshot_checkout_bytes(tree)
        subprocess.run(command, cwd=tree, env=environment, check=True, capture_output=True, text=True)
        files_after = snapshot_checkout_bytes(tree)
        assert files_before == files_after, 'second regeneration changed files'
        print(f'Temporary tree cleaned: {len(files_after)} files, {sum(map(len, files_after.values()))} bytes')
    print('Capability regeneration roundtrip: PASS')


if __name__ == '__main__':
    verify_regeneration_roundtrip()
