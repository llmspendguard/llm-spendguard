"""Run release workflow script imports without interpreter site hooks."""
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

RELEASE_WORKFLOW_ROOT = Path(__file__).resolve().parents[1]
RELEASE_WORKFLOW_FILE = RELEASE_WORKFLOW_ROOT / '.github' / 'workflows' / 'release.yml'
RELEASE_SCRIPT_COMMAND = re.compile(r'^\s*((?:[A-Za-z_][A-Za-z_0-9]*=\S+\s+)*)python\s+((?:tests|scripts)/\S+\.py)(?:\s|$)')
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


def release_script_import_commands(workflow_text):
    commands = []
    for line in workflow_text.splitlines():
        match = RELEASE_SCRIPT_COMMAND.match(line)
        if match:
            assignments = dict(token.split('=', 1) for token in shlex.split(match.group(1)))
            commands.append((match.group(2), assignments.get('PYTHONPATH', '')))
    return commands


def check_release_workflow_script_imports():
    commands = release_script_import_commands(RELEASE_WORKFLOW_FILE.read_text())
    assert commands, 'release workflow has no repository Python script commands'
    for script, pythonpath in commands:
        environment = os.environ.copy()
        for key in ('PYTHONPATH', 'PYTHONHOME', 'PYTHONUSERBASE'):
            environment.pop(key, None)
        if pythonpath:
            environment['PYTHONPATH'] = pythonpath
        result = subprocess.run(
            [sys.executable, '-S', '-c', RELEASE_IMPORT_PROBE, str((RELEASE_WORKFLOW_ROOT / script).parent), script],
            cwd=RELEASE_WORKFLOW_ROOT, env=environment, capture_output=True, text=True,
        )
        assert result.returncode == 0, f'{script} PYTHONPATH={pythonpath!r}:\n{result.stderr}'
    print(f'release workflow script imports: PASS ({len(commands)} commands)')


if __name__ == '__main__':
    check_release_workflow_script_imports()
