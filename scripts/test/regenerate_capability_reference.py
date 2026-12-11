"""Regenerate or check registry-derived contributor artifacts and surface pins."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True

REGEN_ROOT = Path(__file__).resolve().parents[2]
REGEN_TESTS = REGEN_ROOT / 'tests'
REGEN_REFERENCE = Path('docs/CAPABILITY_REFERENCE.md')
REGEN_SCORECARD = Path('docs/CAPABILITY_SCORECARD.txt')
REGEN_EDITABLE = Path('src/spendguard/interface/capability_catalog_editable.sqlite3')
sys.path.insert(0, str(REGEN_TESTS))
from test_capability_surface_output_pins import (  # noqa: E402
    PIN_PATH, collect_capability_surface_output_pins, digest_capability_surface_outputs,
)


def collect_regeneration_api_digest():
    """Collect the interpreter-specific API pin in a fresh process."""
    return digest_capability_surface_outputs(collect_capability_surface_output_pins())['api']


def find_regeneration_interpreters(overrides):
    """Use the running interpreter and explicitly supplied interpreter modes."""
    found = dict(overrides)
    candidates = [Path(sys.executable)]
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-interpreter-probe-') as userbase:
        env = os.environ.copy()
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        env.pop('PYTHONNOUSERSITE', None)
        env['PYTHONUSERBASE'] = userbase
        for candidate in candidates:
            if len(found) == 2:
                break
            if not candidate.is_file():
                continue
            probe = subprocess.run([str(candidate), '-c',
                                    'import sys; print(int("sitecustomize" in sys.modules))'],
                                   env=env, text=True, capture_output=True, check=True)
            key = 'api_hooked' if probe.stdout.strip() == '1' else 'api_hookless'
            found.setdefault(key, candidate)
    missing = {'api_hooked', 'api_hookless'} - found.keys()
    if missing:
        print(f'Interpreter modes unavailable: {sorted(missing)}; existing pins retained when available')
    return found


def collect_regeneration_digests(outputs, interpreters):
    """Use the pin collector for all projections, including both API environments."""
    digests = digest_capability_surface_outputs(outputs)
    digests.pop('api')
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-regeneration-') as userbase:
        for name, interpreter in interpreters.items():
            env = os.environ.copy()
            env['PYTHONDONTWRITEBYTECODE'] = '1'
            if name == 'api_hookless':
                env.pop('PYTHONNOUSERSITE', None)
                env['PYTHONUSERBASE'] = userbase
            process = subprocess.run([str(interpreter), str(Path(__file__).resolve()), '--api-digest'],
                                     cwd=REGEN_ROOT, env=env, text=True, capture_output=True, check=True)
            digests[name] = process.stdout.strip()
    return digests


def editable_catalogue_is_current():
    """Test the optional editable catalogue by its compiler's source key."""
    from spendguard.interface.capability_ast_source_extraction import capability_catalog_source_key
    from spendguard.interface.capability_catalog_connection import capability_open_matching_catalog
    path = REGEN_ROOT / REGEN_EDITABLE
    if not path.is_file():
        return True
    connection = capability_open_matching_catalog(path, capability_catalog_source_key())
    if connection is None:
        return False
    connection.close()
    return True


def regenerate_registry_artifacts(check, interpreters):
    """Compare or publish generated texts, all surface pins, and the optional catalogue."""
    outputs = collect_capability_surface_output_pins()
    digests = collect_regeneration_digests(outputs, interpreters)
    try:
        expected = json.loads(PIN_PATH.read_text(encoding='utf-8'))
        if not isinstance(expected, dict) or not all(isinstance(value, str) for value in expected.values()):
            raise ValueError('pin fixture must map names to digests')
        pin_invalid = False
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        expected = {}
        pin_invalid = True
    missing_modes = {'api_hooked', 'api_hookless'} - digests.keys()
    if not check and missing_modes and (pin_invalid or not missing_modes <= expected.keys()):
        raise RuntimeError(f'cannot rebuild unavailable interpreter pins: {sorted(missing_modes)}; supply interpreter options')
    digests.update({name: expected[name] for name in missing_modes if name in expected})
    stale = {name for name in expected.keys() | digests.keys() if expected.get(name) != digests.get(name)}
    if pin_invalid:
        stale.add(str(PIN_PATH.relative_to(REGEN_ROOT)))
    texts = {REGEN_REFERENCE: outputs['reference'], REGEN_SCORECARD: outputs['scorecard']}
    for path, content in texts.items():
        target = REGEN_ROOT / path
        if not target.is_file() or target.read_text(encoding='utf-8') != content:
            stale.add(str(path))
            if not check:
                target.write_text(content, encoding='utf-8')
    if not editable_catalogue_is_current():
        stale.add(str(REGEN_EDITABLE))
        if not check:
            from spendguard.interface.capability_catalog_regeneration import regenerate_capability_sqlite
            from spendguard.interface.capability_sqlite_compiler import compile_capability_sqlite
            regenerate_capability_sqlite(compile_capability_sqlite, REGEN_ROOT / REGEN_EDITABLE)
    if not check and (pin_invalid or expected != digests):
        ordered = {key: digests[key] for key in expected if key in digests}
        ordered.update({key: value for key, value in digests.items() if key not in ordered})
        PIN_PATH.write_text(json.dumps(ordered, indent=2) + '\n', encoding='utf-8')
    for name in sorted(stale):
        print(f'stale: {name}' if check else f'regenerated: {name}')
    return int(check and bool(stale))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='report stale outputs without writing')
    parser.add_argument('--api-digest', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--hooked-python', type=Path, help='interpreter with the startup hook')
    parser.add_argument('--hookless-python', type=Path, help='interpreter without the startup hook')
    args = parser.parse_args()
    if args.api_digest:
        print(collect_regeneration_api_digest())
        return 0
    overrides = {name: path.absolute() for name, path in
                 (('api_hooked', args.hooked_python), ('api_hookless', args.hookless_python)) if path}
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-regeneration-home-') as home:
        os.environ['SPENDGUARD_HOME'] = home
        return regenerate_registry_artifacts(args.check, find_regeneration_interpreters(overrides))


if __name__ == '__main__':
    raise SystemExit(main())
