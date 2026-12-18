"""Compile synthetic bindings and reject unproven adapter relationships."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-core-classification-")
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile


SYNTHETIC_SOURCE = '''\ndef fixture_class_core(value):\n    return value\n\ndef fixture_class_adapter(value):\n    return fixture_class_core(value)\n\ndef fixture_class_other(value):\n    return value + 1\n\ndef fixture_class_two_calls(value):\n    fixture_class_other(value)\n    return fixture_class_core(value)\n\ndef fixture_class_rebound(value):\n    fixture_class_core = fixture_class_other\n    return fixture_class_core(value)\n\ndef fixture_class_work(value):\n    value += 1\n    return fixture_class_core(value)\n'''
SYNTHETIC_MODULE = 'spendguard.capability_classification_fixture'
SYNTHETIC_SOURCE += '''\ndef fixture_class_missing_argument(value):\n    return fixture_class_core()\n\nasync def fixture_class_async_core(value):\n    return value\n\nasync def fixture_class_unawaited(value):\n    return fixture_class_async_core(value)\n\ndef fixture_class_sync_coroutine(value):\n    return fixture_class_async_core(value)\n\nasync def fixture_class_awaited(value):\n    return await fixture_class_async_core(value)\n\ndef fixture_class_unknown_keyword(value):\n    return fixture_class_core(unknown=value)\n'''
SYNTHETIC_SOURCE += '''\ndef fixture_class_generator(value):\n    yield value\n\ndef fixture_class_unentered_generator(value):\n    return fixture_class_generator(value)\n'''
SYNTHETIC_SOURCE += '''\nasync def fixture_class_async_sync(value):\n    return fixture_class_core(value)\n'''
SYNTHETIC_CASES = (
    ('SINGLE', ('fixture_class_core', 'fixture_class_core')),
    ('ADAPTED', ('fixture_class_core', 'fixture_class_adapter')),
    ('DIVERGENT', ('fixture_class_core', 'fixture_class_other')),
    ('UNREVIEWED_PARTIAL', ('fixture_class_core', 'fixture_class_missing')),
    ('UNREVIEWED_NONE', ('fixture_class_missing',)),
    ('UNREVIEWED_SPLIT', ('fixture_class_core', 'fixture_class_other', 'fixture_class_missing')),
    ('DIVERGENT', ('fixture_class_core', 'fixture_class_two_calls')),
    ('DIVERGENT', ('fixture_class_core', 'fixture_class_rebound')),
    ('DIVERGENT', ('fixture_class_core', 'fixture_class_work')),
    ('DIVERGENT', ('fixture_class_core', 'fixture_class_missing_argument')),
    ('DIVERGENT', ('fixture_class_async_core', 'fixture_class_unawaited')),
    ('DIVERGENT', ('fixture_class_async_core', 'fixture_class_sync_coroutine')),
    ('DIVERGENT', ('fixture_class_async_core', 'fixture_class_awaited')),
    ('DIVERGENT', ('fixture_class_core', 'fixture_class_unknown_keyword')),
    ('DIVERGENT', ('fixture_class_generator', 'fixture_class_unentered_generator')),
)
SYNTHETIC_SURFACE_CASES = (
    ('DIVERGENT', 'fixture_class_other'),
    ('UNREVIEWED_PARTIAL', 'fixture_class_missing'),
)
SYNTHETIC_COMPILER = '''\nimport importlib.util\nfrom pathlib import Path\nimport sys\nimport types\npackage = Path(sys.argv[1])\nfor name, directory in (("spendguard", package), ("spendguard.interface", package / "interface")):\n    module = types.ModuleType(name)\n    module.__path__ = [str(directory)]\n    module.__file__ = str(directory / "__init__.py")\n    module.__spec__ = importlib.util.spec_from_file_location(name, module.__file__, submodule_search_locations=[str(directory)])\n    sys.modules[name] = module\nfrom spendguard.interface.capability_sqlite_compiler import compile_capability_sqlite\ncompile_capability_sqlite(sys.argv[2])\n'''


def verify_capability_surface_coroutine_matrix():
    """Each synchronous invoker must enter the adapter and return the core result."""
    import ast
    from unittest.mock import patch
    from spendguard.interface import capability_core_classification as classifier

    tree = ast.parse(SYNTHETIC_SOURCE)
    functions = {node.name: node for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for function in functions.values():
        function.capability_source_module = SYNTHETIC_MODULE
        function.capability_source_qualified = function.name
        function.capability_source_tree = tree
    cases = (
        ('fixture_class_adapter', 'fixture_class_core', True),
        ('fixture_class_sync_coroutine', 'fixture_class_async_core', False),
        ('fixture_class_async_sync', 'fixture_class_core', False),
        ('fixture_class_awaited', 'fixture_class_async_core', False),
    )
    with patch.object(classifier, 'capability_static_lookup', side_effect=lambda module, parts, seen, root: functions[parts[0]]):
        for surface in ('CLI', 'API', 'MCP'):
            for adapter, core, proven in cases:
                result = classifier.capability_adapter_callee(functions[adapter])
                assert (result == f'{SYNTHETIC_MODULE}:{core}') == proven, (surface, adapter, core, result)
        # Reconstruct the pre-fix function from its AST and prove its false positives.
        import inspect
        source = ast.parse(inspect.getsource(classifier.capability_adapter_callee))
        body = source.body[0].body
        source.body[0].body = [node for node in body if not (
            isinstance(node, ast.If) and isinstance(node.test, ast.Call)
            and isinstance(node.test.func, ast.Name) and node.test.func.id == 'isinstance'
            and isinstance(node.test.args[1], ast.Attribute) and node.test.args[1].attr == 'AsyncFunctionDef')]
        namespace = dict(classifier.__dict__)
        exec(compile(ast.fix_missing_locations(source), '<pre-fix classifier>', 'exec'), namespace)
        old = namespace['capability_adapter_callee']
        for adapter, core, proven in cases:
            if adapter in ('fixture_class_async_sync', 'fixture_class_awaited'):
                assert not proven and old(functions[adapter]) == f'{SYNTHETIC_MODULE}:{core}'


def run_capability_core_classification_checks():
    """Use the real compiler, a temporary registry and source, and no imported fixture code."""
    from spendguard.interface import capability_sqlite_compiler as compiler
    from spendguard.interface.capability_registry import CAPABILITY_REGISTRY_RESOURCE

    with tempfile.TemporaryDirectory(prefix='spendguard-agent-classification-') as directory:
        root = Path(directory)
        package = root / 'src' / 'spendguard'
        shutil.copytree(Path(compiler.__file__).resolve().parents[1], package,
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.sqlite3'))
        (package / 'capability_classification_fixture.py').write_text(SYNTHETIC_SOURCE, encoding='utf-8')
        registry = package / 'interface' / CAPABILITY_REGISTRY_RESOURCE
        template = json.loads(registry.read_text(encoding='utf-8').splitlines()[0])
        rows = []
        for index, (_, functions) in enumerate(SYNTHETIC_CASES):
            references = [f'{SYNTHETIC_MODULE}:{function}' for function in functions]
            row = dict(template, id=f'T{index}', semantic_id=f'fixture_class_{index}',
                       core_bindings=[{'reference': ref, 'kind': 'public_core', 'anchors': []} for ref in references],
                       parameters=[], variants=[{'reference': ref, 'parameters': [], 'returns': '',
                                                'documentation': '', 'source': 'fixture',
                                                'surface_restrictions': {'MCP': 'fixture'}} for ref in references], surfaces=[
                           {'surface': 'CLI', 'present': False, 'names': [], 'absence_classification': 'DELIBERATE',
                            'reason': 'fixture absence', 'documentation': None, 'evidence': []},
                           {'surface': 'API', 'present': True, 'names': references, 'absence_classification': None,
                            'reason': '', 'documentation': 'DOC-OK', 'evidence': []},
                           {'surface': 'MCP', 'present': False, 'names': [], 'absence_classification': 'GAP',
                            'reason': 'fixture gap', 'documentation': None, 'evidence': []},
                       ])
            rows.append(row)
        for offset, (_, surface_function) in enumerate(SYNTHETIC_SURFACE_CASES, start=len(rows)):
            core = f'{SYNTHETIC_MODULE}:fixture_class_core'
            surface_target = f'{SYNTHETIC_MODULE}:{surface_function}'
            row = dict(rows[0], id=f'T{offset}', semantic_id=f'fixture_surface_{offset}',
                       core_bindings=[{'reference': core, 'kind': 'public_core', 'anchors': []}],
                       variants=[{'reference': surface_target, 'parameters': [], 'returns': '',
                                  'documentation': '', 'source': 'fixture',
                                  'surface_restrictions': {'MCP': 'fixture'}}],
                       surfaces=[dict(surface, names=[surface_target]) if surface['surface'] == 'API' else surface
                                 for surface in rows[0]['surfaces']])
            rows.append(row)
        registry.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        catalog = root / 'catalog.sqlite3'
        subprocess.run([sys.executable, '-I', '-S', '-c', SYNTHETIC_COMPILER, str(package), str(catalog)],
                       check=True, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
        with sqlite3.connect(catalog) as connection:
            for index, (expected, functions) in enumerate(SYNTHETIC_CASES):
                identity = f'T{index}'
                actual = connection.execute(
                    'SELECT class, core_reference FROM capability_core_classification WHERE capability_id = ?',
                    (identity,),
                ).fetchone()
                assert actual is not None and actual[0] == expected, (identity, expected, actual)
                if expected in ('SINGLE', 'ADAPTED'):
                    assert actual[1] == f'{SYNTHETIC_MODULE}:{functions[0]}', actual
                else:
                    assert actual[1] is None, actual
            for offset, (expected, _) in enumerate(SYNTHETIC_SURFACE_CASES, start=len(SYNTHETIC_CASES)):
                actual = connection.execute(
                    'SELECT class, core_reference FROM capability_core_classification WHERE capability_id = ?',
                    (f'T{offset}',),
                ).fetchone()
                assert actual == (expected, None), (offset, expected, actual)
            partial = connection.execute(
                'SELECT candidate_core, unresolved_count FROM capability_core_classification WHERE capability_id = ?', ('T3',)
            ).fetchone()
            assert partial == (f'{SYNTHETIC_MODULE}:fixture_class_core', 1), partial
            for index, _ in enumerate(SYNTHETIC_CASES):
                identity = f'T{index}'
                surfaces = dict(connection.execute(
                    'SELECT surface, binding_kind FROM capability_surface_binding WHERE capability_id = ?', (identity,)
                ))
                assert surfaces['CLI'] == 'absent-deliberate', surfaces
                assert surfaces['MCP'] == 'absent-undeclared', surfaces
                assert len(surfaces) == 3, surfaces
            reasons = connection.execute(
                "SELECT unresolved_reason FROM core_binding WHERE capability_id = ? AND resolved = 0", ('T3',)
            ).fetchall()
            assert reasons and all(reason and reason.startswith('UNREVIEWED:') for (reason,) in reasons), reasons
            unresolved_surface = connection.execute(
                'SELECT unresolved_reason FROM capability_core_candidate WHERE capability_id = ? AND unresolved_reason IS NOT NULL',
                (f'T{len(SYNTHETIC_CASES) + 1}',),
            ).fetchall()
            assert unresolved_surface and unresolved_surface[0][0].startswith('UNREVIEWED:'), unresolved_surface
        classifier = package / 'interface' / 'capability_core_classification.py'
        with classifier.open('a', encoding='utf-8') as source:
            source.write('\nfixture_current_classifier = capability_classify_core_bindings\n'
                         'def fixture_legacy_unreviewed_classifier(bindings):\n'
                         '    kind, core, candidates = fixture_current_classifier(bindings)\n'
                         '    if kind.startswith("UNREVIEWED_"):\n'
                         '        kind = "UNREVIEWED"\n'
                         '    return kind, core, candidates\n'
                         'capability_classify_core_bindings = fixture_legacy_unreviewed_classifier\n'
                         'def capability_classification_bindings(capability, dispatch, connection):\n'
                         '    return list(capability.core_bindings)\n')
        old_catalog = root / 'without-surface-targets.sqlite3'
        subprocess.run([sys.executable, '-I', '-S', '-c', SYNTHETIC_COMPILER, str(package), str(old_catalog)],
                       check=True, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
        with sqlite3.connect(old_catalog) as connection:
            old_partial = connection.execute(
                'SELECT class FROM capability_core_classification WHERE capability_id = ?', ('T3',)
            ).fetchone()
            assert old_partial == ('UNREVIEWED',) and old_partial[0] != 'UNREVIEWED_PARTIAL', old_partial
            for offset, (expected, _) in enumerate(SYNTHETIC_SURFACE_CASES, start=len(SYNTHETIC_CASES)):
                previous = connection.execute(
                    'SELECT class, core_reference FROM capability_core_classification WHERE capability_id = ?',
                    (f'T{offset}',),
                ).fetchone()
                assert previous[0] == 'SINGLE' and previous[0] != expected, previous
    print('synthetic classification: four classes and unsafe adapter cases passed')


if __name__ == '__main__':
    verify_capability_surface_coroutine_matrix()
    run_capability_core_classification_checks()
