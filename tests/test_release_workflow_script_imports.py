"""Check every release workflow repository Python import without site hooks."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-release-workflow-script-imports-")
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

import yaml

RELEASE_WORKFLOW_ROOT = Path(__file__).resolve().parents[1]
RELEASE_WORKFLOW_FILE = RELEASE_WORKFLOW_ROOT / '.github' / 'workflows' / 'release.yml'
RELEASE_REPOSITORY_FILE = re.compile(r'(?<![\w])(?:\./)?(?:tests|scripts)/[^\s\'";|&()]+\.py\b')
RELEASE_REPOSITORY_MODULE = re.compile(r'(?<![\w.])(?:spendguard|tests|scripts)(?:\.[\w]+)*(?![\w.])')
RELEASE_MODULE_MENTION = re.compile(r'(?<![\w])\-m\s+(?:spendguard|tests|scripts)(?:\.[\w]+)*(?![\w.])')
RELEASE_INTERPRETER = re.compile(r'python(?:\d+(?:\.\d+)*)?\Z')
RELEASE_ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z_0-9]*=.*\Z', re.DOTALL)
RELEASE_HEREDOC = re.compile(r'<<-?\s*[\'"]?([A-Za-z_][A-Za-z_0-9]*)[\'"]?')
RELEASE_IMPORT_PROBE = '''
import importlib.machinery, os, runpy, sys
class DeclaredSpendguardPath:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "spendguard":
            declared = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
            spec = importlib.machinery.PathFinder.find_spec(fullname, declared)
            if spec is None:
                raise ModuleNotFoundError("No module named 'spendguard'", name=fullname)
            return spec
sys.meta_path.insert(0, DeclaredSpendguardPath())
sys.path.insert(0, sys.argv[1])
runpy.run_path(sys.argv[2], run_name="workflow_import_probe")
'''


def release_workflow_runs(workflow_text):
    """Read YAML nodes to retain the location of each run scalar."""
    root = yaml.compose(workflow_text)
    def mapping(node):
        return {key.value: value for key, value in node.value}
    jobs = mapping(root).get('jobs')
    if jobs is None:
        return []
    runs = []
    for _, job in jobs.value:
        steps = mapping(job).get('steps')
        if steps:
            for step in steps.value:
                run = mapping(step).get('run')
                if run is not None:
                    assert isinstance(run, yaml.ScalarNode), f'line {run.start_mark.line + 1}: run must be scalar'
                    runs.append((run.value, run.start_mark.line + 1 + (run.style in ('|', '>'))))
    return runs


def release_shell_lines(script, start_line):
    """Join shell continuations and omit heredoc data, retaining command locations."""
    lines = script.splitlines()
    pending = ''
    location = start_line
    heredoc = None
    for offset, line in enumerate(lines):
        if heredoc is not None:
            if line.strip() == heredoc:
                heredoc = None
            continue
        if not pending:
            location = start_line + offset
        pending += line
        if pending.endswith('\\'):
            pending = pending[:-1]
            continue
        try:
            shlex.split(pending, comments=True)
        except ValueError as error:
            if str(error) == 'No closing quotation':
                pending += '\n'
                continue
            raise AssertionError(f'line {location}: invalid shell input: {pending}') from error
        yield pending, location
        match = RELEASE_HEREDOC.search(pending)
        if match:
            heredoc = match.group(1)
        pending = ''
    assert not pending and heredoc is None, f'line {location}: incomplete shell input'


def release_command_words(line, location):
    try:
        lexer = shlex.shlex(line, posix=True, punctuation_chars=';&|')
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError as error:
        raise AssertionError(f'line {location}: cannot parse shell command: {line}') from error
    current = []
    for word in words:
        if word in (';', '&&', '||', '|', '&'):
            if current:
                yield current
            current = []
        else:
            current.append(word)
    if current:
        yield current


def release_parse_command(words, location):
    raw = ' '.join(words)
    files = RELEASE_REPOSITORY_FILE.findall(raw)
    module_mentioned = bool(RELEASE_MODULE_MENTION.search(raw))
    index = 0
    assignments = {}
    while index < len(words) and RELEASE_ASSIGNMENT.fullmatch(words[index]):
        key, value = words[index].split('=', 1)
        assignments[key] = value
        index += 1
    if index < len(words) and words[index] == 'env':
        index += 1
        while index < len(words) and RELEASE_ASSIGNMENT.fullmatch(words[index]):
            key, value = words[index].split('=', 1)
            assignments[key] = value
            index += 1
    remaining = words[index:]
    if remaining and RELEASE_INTERPRETER.fullmatch(Path(remaining[0]).name):
        if len(remaining) >= 3 and remaining[1] == '-m' and RELEASE_REPOSITORY_MODULE.fullmatch(remaining[2]):
            raise AssertionError(f'line {location}: repository module invocation requires guard extension: {raw}')
        if len(remaining) >= 2 and RELEASE_REPOSITORY_FILE.fullmatch(remaining[1]):
            if len(files) != 1 or any(char in remaining[1] for char in '$`'):
                raise AssertionError(f'line {location}: ambiguous repository invocation: {raw}')
            return (remaining[1], assignments.get('PYTHONPATH', ''), shlex.join(words))
    if files or module_mentioned:
        raise AssertionError(f'line {location}: cannot parse repository Python invocation: {raw}')
    return None


def release_script_import_commands(workflow_text, root=RELEASE_WORKFLOW_ROOT):
    commands = []
    for script, line_number in release_workflow_runs(workflow_text):
        for line, location in release_shell_lines(script, line_number):
            for words in release_command_words(line, location):
                shell_paths = [word for word in words if re.fullmatch(r'(?:\./)?scripts/[^\s]+\.sh', word)]
                if shell_paths:
                    assert len(words) == 2 and words[0] in ('bash', 'sh') and len(shell_paths) == 1, (
                        f'line {location}: cannot parse shell script invocation: {line}'
                    )
                    shell_path = shell_paths[0]
                    for nested, nested_line in release_shell_lines((root / shell_path).read_text(), 1):
                        for nested_words in release_command_words(nested, nested_line):
                            if any(re.fullmatch(r'[^\s]+\.sh', word) for word in nested_words):
                                raise AssertionError(f'{shell_path}:{nested_line}: nested shell script; extend guard')
                            command = release_parse_command(nested_words, f'{location} ({shell_path}:{nested_line})')
                            if command:
                                commands.append(command)
                else:
                    command = release_parse_command(words, location)
                    if command:
                        commands.append(command)
    return commands


def release_probe_commands(commands, root=RELEASE_WORKFLOW_ROOT):
    assert commands, 'release workflow has no repository Python script commands'
    for script, pythonpath, display in commands:
        environment = os.environ.copy()
        for key in ('PYTHONPATH', 'PYTHONHOME', 'PYTHONUSERBASE'):
            environment.pop(key, None)
        if pythonpath:
            environment['PYTHONPATH'] = pythonpath
        result = subprocess.run(
            [sys.executable, '-S', '-c', RELEASE_IMPORT_PROBE, str((root / script).parent), script],
            cwd=root, env=environment, capture_output=True, text=True,
        )
        assert result.returncode == 0, f'{display}:\n{result.stderr}'


def check_release_workflow_parser_pins():
    def workflow(run):
        return 'jobs:\n  test:\n    steps:\n      - ' + run + '\n'
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / 'tests').mkdir()
        (root / 'src' / 'spendguard').mkdir(parents=True)
        (root / 'src' / 'spendguard' / '__init__.py').write_text('')
        (root / 'tests' / 'x.py').write_text('import spendguard\n')
        inline = release_script_import_commands(workflow('run: python tests/x.py'), root)
        try:
            release_probe_commands(inline, root)
        except AssertionError as error:
            assert 'spendguard' in str(error)
        else:
            raise AssertionError('inline missing PYTHONPATH was accepted')
        for run in ('run: env PYTHONPATH=src python tests/x.py',
                    'run: |+\n          true && PYTHONPATH=src python3.12 "tests/x.py"',
                    'run: >-\n          env PYTHONPATH=src python3 tests/x.py',
                    'run: |\n          false || true; PYTHONPATH=src \\\n            python tests/x.py'):
            release_probe_commands(release_script_import_commands(workflow(run), root), root)
        (root / 'scripts').mkdir()
        shell = root / 'scripts' / 'check.sh'
        shell.write_text('env PYTHONPATH=src python tests/x.py\n')
        release_probe_commands(release_script_import_commands(workflow('run: bash scripts/check.sh'), root), root)
        shell.write_text('bash nested.sh\n')
        try:
            release_script_import_commands(workflow('run: bash scripts/check.sh'), root)
        except AssertionError as error:
            assert 'scripts/check.sh:1' in str(error) and 'extend guard' in str(error)
        else:
            raise AssertionError('nested shell script was accepted')
        for run in ('run: python -m tests.x', 'run: wrapper python tests/x.py',
                    'run: |\n          PYTHONPATH=src python tests/x.py; wrapper python tests/x.py'):
            try:
                release_script_import_commands(workflow(run), root)
            except AssertionError as error:
                assert 'line ' in str(error) and ('tests.x' in str(error) or 'tests/x.py' in str(error))
            else:
                raise AssertionError(f'unparseable command was accepted: {run}')


def check_release_workflow_script_imports():
    check_release_workflow_parser_pins()
    commands = release_script_import_commands(RELEASE_WORKFLOW_FILE.read_text())
    expected = [
        'python scripts/ci/ci_tree_evidence.py publish',
        'PYTHONPATH=src python tests/test_packaging_data_files.py --archives dist',
        'PYTHONPATH=src python tests/test_packaging_data_files.py dist',
    ]
    assert [command[2] for command in commands] == expected, commands
    release_probe_commands(commands)
    print(f'release workflow script imports: PASS {expected}')


if __name__ == '__main__':
    check_release_workflow_script_imports()
