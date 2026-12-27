"""A child that hides from the recorder, or ends abruptly, still leaves its evidence.

Every case runs a real parent and a real child under the recorder. The child imports a
module that exists only for the case, so the module's path in the evidence proves that
the child was observed and that the parent was not the one that loaded it.
"""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-hidden-children-evidence-')

import json
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

HIDDEN_CHILD_REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HIDDEN_CHILD_REPOSITORY))
from scripts.test import test_dependency_recording as hidden_child_recorder  # noqa: E402

HIDDEN_CHILD_MODULE = 'hidden_child_fixture_module'
# Every child keeps these, so that no start-up hook in the interpreter uses the real home.
HIDDEN_CHILD_KEPT_VARIABLES = ('HOME', 'SPENDGUARD_HOME')
HIDDEN_CHILD_JOURNALS = '*.journal.jsonl'
HIDDEN_CHILD_FAILURE_STATUS = 3
# What a program can see of the way it was started.
HIDDEN_CHILD_SELF_REPORT = (
    "import json, os, sys\n"
    "print(json.dumps([sys.argv, sys.orig_argv, sys.path, os.environ.get('PYTHONPATH'),\n"
    "                  sorted(name for name in os.environ if 'ORIGINAL_PYTHONPATH' in name),\n"
    "                  __name__, globals().get('__file__'), 'sitecustomize' in sys.modules]))\n")


class HiddenChildCase:
    """One scratch repository fixture module and one record directory."""

    def __enter__(self):
        self._fixture = tempfile.TemporaryDirectory()
        self._records = tempfile.TemporaryDirectory()
        self.fixture, self.records = Path(self._fixture.name), Path(self._records.name)
        subprocess.run(['git', 'init', '-q'], cwd=self.fixture, check=True)
        shutil.copytree(HIDDEN_CHILD_REPOSITORY / 'src', self.fixture / 'src')
        recorder_directory = self.fixture / 'scripts' / 'test'
        shutil.copytree(HIDDEN_CHILD_REPOSITORY / 'scripts' / 'test', recorder_directory)
        self.recorder_path = recorder_directory / 'test_dependency_recording.py'
        spec = importlib.util.spec_from_file_location('hidden_child_scratch_dependency_recorder', self.recorder_path)
        self.recorder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.recorder)
        self.module = self.fixture / (HIDDEN_CHILD_MODULE + '.py')
        self.module.write_text('def loaded():\n    return True\n')
        self.module_path = self.module.relative_to(self.fixture).as_posix()
        self.load = (f"import sys; sys.path.insert(0, {str(self.fixture)!r}); import {HIDDEN_CHILD_MODULE}; "
                     f"{HIDDEN_CHILD_MODULE}.loaded()\n")
        return self

    def __exit__(self, *_):
        self._fixture.cleanup()
        self._records.cleanup()

    def environment(self, recorded=True):
        env = {name: value for name, value in os.environ.items()
               if not name.startswith(('COVERAGE', 'SPENDGUARD_TEST_DEPENDENCY'))}
        env['PYTHONPATH'] = str(self.fixture / 'src')
        return (self.recorder.dependency_recording_environment(env, str(self.records)) if recorded else env)

    def run_parent(self, program, *, recorded=True):
        result = subprocess.run([sys.executable, '-c', 'import json, os, signal, subprocess, sys\n'
                                 + textwrap.dedent(program)], env=self.environment(recorded),
                                cwd=self.fixture, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def evidence(self, *, tracked_paths=frozenset()):
        sys.path.insert(0, str(self.recorder_path.parent))
        try:
            return self.recorder.merge_dependency_process_records(
                str(self.records), source_scope_cache={'tracked_paths': tracked_paths})
        finally:
            sys.path.pop(0)

    def require_child_observed(self):
        evidence = self.evidence()
        assert self.module_path in evidence['paths'], (self.module_path, evidence['reasons'])
        assert evidence['complete'], evidence['reasons']
        assert evidence['units'][self.module_path] == ['<module>', 'loaded'], evidence['units'][self.module_path]
        return evidence


def test_killed_child_keeps_what_it_loaded():
    with HiddenChildCase() as case:
        child = case.load + 'import os, signal; os.kill(os.getpid(), signal.SIGKILL)'
        case.run_parent(f"assert subprocess.run([sys.executable, '-c', {child!r}]).returncode == -signal.SIGKILL")
        case.require_child_observed()


def test_child_that_skips_its_exit_handlers_keeps_what_it_loaded():
    for start in ("pid = os.fork()\nif not pid:\n    exec({load!r}); os._exit(0)\nos.waitpid(pid, 0)",
                  "subprocess.run([sys.executable, '-c', {load!r} + 'import os; os._exit(0)'], check=True)"):
        with HiddenChildCase() as case:
            case.run_parent(start.format(load=case.load))
            case.require_child_observed()


def test_image_replacement_keeps_what_both_images_loaded():
    with HiddenChildCase() as case:
        case.run_parent(f"exec({case.load!r})\nos.execv(sys.executable, [sys.executable, '-c', 'pass'])")
        case.require_child_observed()
    with HiddenChildCase() as case:
        case.run_parent(f"os.execv(sys.executable, [sys.executable, '-c', {case.load!r}])")
        evidence = case.evidence()
        assert evidence['complete'] and case.module_path in evidence['paths'], evidence['reasons']


def test_child_without_recorder_variables_is_observed():
    with HiddenChildCase() as case:
        case.run_parent(f"""
            env = {{k: v for k, v in os.environ.items() if not k.startswith(('SPENDGUARD_TEST', 'COVERAGE'))}}
            subprocess.run([sys.executable, '-c', {case.load!r}], env=env, check=True)""")
        case.require_child_observed()


def test_child_with_replaced_python_path_is_observed():
    for change in ("env.pop('PYTHONPATH')", "env['PYTHONPATH'] = ''", "env['PYTHONPATH'] = os.getcwd()",
                   f"env = {{name: env[name] for name in {HIDDEN_CHILD_KEPT_VARIABLES!r}}}"):
        with HiddenChildCase() as case:
            case.run_parent(f"env = dict(os.environ)\n{change}\n"
                            f"subprocess.run([sys.executable, '-c', {case.load!r}], env=env, check=True)")
            case.require_child_observed()


def test_child_behind_another_startup_module_is_observed():
    with HiddenChildCase() as case, tempfile.TemporaryDirectory() as startup:
        Path(startup, 'sitecustomize.py').write_text("import os; os.environ['OTHER_STARTUP_RAN'] = 'yes'\n")
        child = case.load + "import os; assert os.environ['OTHER_STARTUP_RAN'] == 'yes'"
        case.run_parent(f"env = dict(os.environ, PYTHONPATH={startup!r} + os.pathsep + os.environ['PYTHONPATH'])\n"
                        f"subprocess.run([sys.executable, '-c', {child!r}], env=env, check=True)")
        case.require_child_observed()


def test_child_started_without_closing_descriptors_is_observed():
    with HiddenChildCase() as case:
        case.run_parent(f"subprocess.run([sys.executable, '-c', {case.load!r}], "
                        f"env={{name: os.environ[name] for name in {HIDDEN_CHILD_KEPT_VARIABLES!r}}}, "
                        "close_fds=False, check=True)")
        case.require_child_observed()


def test_isolated_child_is_observed_for_each_way_to_name_a_program():
    for options in (['-I', '-S'], ['-S'], ['-I'], ['-E']):
        for form in ('-c', 'script', '-m'):
            with HiddenChildCase() as case:
                script = case.fixture / 'hidden_child_program.py'
                script.write_text(case.load)
                named = {'-c': ['-c', case.load], 'script': [str(script)], '-m': ['-m', 'hidden_child_program']}[form]
                if form == '-m' and '-I' in options:
                    continue  # An isolated interpreter does not search the working directory.
                case.run_parent(f"subprocess.run([sys.executable, *{options + named!r}], check=True)")
                evidence = case.require_child_observed()
                if form != '-c':
                    assert script.relative_to(case.fixture).as_posix() in evidence['paths']


def test_observed_child_sees_the_launch_its_caller_wrote():
    """Command line, import path, environment, output, traceback and status are unchanged."""
    failing = ("import sys\ndef fail():\n    raise ValueError('boom')\n"
               f"sys.exit({HIDDEN_CHILD_FAILURE_STATUS}) if len(sys.argv) > 1 else fail()\n")
    with HiddenChildCase() as case:
        report, failure = case.fixture / 'hidden_child_report.py', case.fixture / 'hidden_child_failure.py'
        report.write_text(HIDDEN_CHILD_SELF_REPORT)
        failure.write_text(failing)
        launches = [options + program
                    for options in ([], ['-I', '-S'], ['-S'], ['-I'], ['-E'], ['-B', '-X', 'utf8', '-S'])
                    for program in (['-c', HIDDEN_CHILD_SELF_REPORT, 'one', '-I'], [str(report), 'one', '-I'],
                                    ['./' + report.name], ['-c', failing], [str(failure)], [str(failure), 'one'])]
        # One parent runs every launch, so a recorded launch is compared with the same plain one.
        program = (f"results = [subprocess.run([sys.executable, *launch], capture_output=True, text=True,\n"
                   f"    env=dict(os.environ, PYTHONPATH={str(case.fixture)!r})) for launch in {launches!r}]\n"
                   "print(json.dumps([[result.returncode, result.stdout, result.stderr] for result in results]))")
        plain, observed = (json.loads(case.run_parent(program, recorded=state)) for state in (False, True))
        for launch, expected, actual in zip(launches, plain, observed, strict=True):
            assert actual == expected, (launch, expected, actual)
        evidence = case.evidence()
        assert evidence['complete'], evidence['reasons']
        assert {path.relative_to(case.fixture).as_posix() for path in (report, failure)} <= set(
            evidence['paths'])


def test_interpreter_without_coverage_is_observed():
    with HiddenChildCase() as case, tempfile.TemporaryDirectory() as directory:
        subprocess.run([sys.executable, '-m', 'venv', '--without-pip', directory], check=True, env=case.environment(False))
        python = str(Path(directory, 'bin', 'python'))
        missing = "import importlib.util; assert importlib.util.find_spec('coverage') is None\n"
        case.run_parent(f"subprocess.run([{python!r}, '-c', {missing + case.load!r}], check=True)")
        case.require_child_observed()


def test_child_recorded_by_the_test_itself_is_recorded_twice():
    with HiddenChildCase() as case, tempfile.TemporaryDirectory() as inner:
        case.run_parent(f"""
            sys.path.insert(0, {str(case.recorder_path.parent)!r})
            from test_dependency_recording import (
                dependency_recording_environment, merge_dependency_process_records)
            launch = {case.load!r}
            nested = 'import subprocess, sys; subprocess.run([sys.executable, "-I", "-S", "-c", ' + repr(launch) + '], check=True)'
            nested += '; subprocess.run([sys.executable, "-c", ' + repr(launch) + '], env=dict(), check=True)'
            subprocess.run([sys.executable, '-c', nested], check=True,
                           env=dependency_recording_environment(os.environ, {inner!r}))
            inner = merge_dependency_process_records({inner!r})
            assert inner['complete'] and {case.module_path!r} in inner['paths'], inner['reasons']""")
        case.require_child_observed()


def test_recorder_started_twice_in_one_process_observes_an_isolated_child():
    """A start-up module that runs the next one can run the recorder's start-up again."""
    with HiddenChildCase() as case:
        case.run_parent(f"""
            startup = os.path.join(os.environ['PYTHONPATH'].split(os.pathsep)[0], 'sitecustomize.py')
            with open(startup) as stream:
                exec(compile(stream.read(), startup, 'exec'), {{'__file__': startup, '__name__': 'sitecustomize'}})
            subprocess.run([sys.executable, '-I', '-S', '-c', {case.load!r}], check=True)""")
        evidence = case.evidence()
        assert case.module_path in evidence['paths'], evidence['reasons']


def test_program_that_the_test_removed_is_not_a_gap():
    with HiddenChildCase() as case:
        case.run_parent(f"subprocess.run([sys.executable, '-c', {case.load!r}], check=True)")
        case.module.unlink()
        evidence = case.evidence()
        assert evidence['complete'] and case.module_path in evidence['paths'], evidence['reasons']
        assert not case.evidence(tracked_paths=frozenset({case.module_path}))['complete'], (
            'a missing tracked file must stay a gap')


def test_lost_or_unusable_journal_stays_incomplete():
    with HiddenChildCase() as case:
        case.run_parent(f"subprocess.run([sys.executable, '-c', {case.load!r} + 'import os; os._exit(0)'], check=True)")
        case.require_child_observed()
        journal, = (path for path in case.records.glob(HIDDEN_CHILD_JOURNALS)
                    if not path.with_name(path.name.replace('.journal.jsonl', '.exit.json')).exists())
        whole = journal.read_text()
        for damaged in ('', whole[:-2], whole.replace('{"journal"', '{"unknown"', 1), whole + '{"unknown": "x"}\n',
                        whole + '{"child_pid": 1}\n' * 2 + '{"launches": {}}\n'):
            journal.write_text(damaged)
            assert not case.evidence()['complete'], damaged[-80:]
        journal.unlink()
        assert not case.evidence()['complete']


def test_recorded_launch_does_not_access_evidence_files():
    with HiddenChildCase() as case:
        case.run_parent(f"""
            events = []
            root = os.path.realpath({str(case.records)!r})
            def audit_launch_evidence(event, args):
                if event in ('open', 'os.listdir', 'os.scandir', 'os.rename', 'os.remove'):
                    for value in args:
                        if isinstance(value, (str, bytes, os.PathLike)):
                            path = os.path.realpath(os.fsdecode(value))
                            if os.path.commonpath((root, path)) == root:
                                events.append((event, path))
            sys.addaudithook(audit_launch_evidence)
            subprocess.run([sys.executable, '-c', 'pass'], check=True)
            assert not events, events
        """)
        journals = hidden_child_recorder.dependency_process_journal
        entries = [journals.read_dependency_journal(path, int(path.name.split('-')[0]))
                   for path in case.records.glob(HIDDEN_CHILD_JOURNALS)]
        assert any(entry['launches'] for entry in entries), entries


def test_journal_that_cannot_be_written_is_removed():
    journals = hidden_child_recorder.dependency_process_journal
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory, 'journal')
        full = []

        def write_until_full(descriptor, data):
            return os.write(descriptor, data[:1] if full else data)

        journal = journals.DependencyProcessJournal(path, write=write_until_full)
        journal.note('opened', 'first')
        assert journals.read_dependency_journal(path, os.getpid())['opened'] == {'first'}
        full.append(True)
        journal.note('opened', 'second')
        assert not path.exists()
        full.clear()
        journal.note('opened', 'third')
        assert not path.exists(), 'evidence after a loss must not look whole'


def test_child_that_still_runs_stays_incomplete():
    with HiddenChildCase() as case:
        child = subprocess.Popen([sys.executable, '-c', case.load + "print('ready', flush=True); sys.stdin.read()"],
                                 env=case.environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            assert child.stdout.readline().strip() == 'ready'
            assert not case.evidence()['complete'], 'a running process can still load more'
        finally:
            child.kill()
            child.communicate()
        case.require_child_observed()


def test_child_that_never_started_the_recorder_stays_incomplete():
    account = hidden_child_recorder.dependency_process_journal.unstarted_dependency_launches
    parent = {'pid': 1, 'parent_pid': 0, 'forked': False}
    popen = {'kind': 'subprocess.Popen', 'argv': ['python', '-c', 'pass']}

    def started(pid, parent_pid=1, forked=False):
        return {'pid': pid, 'parent_pid': parent_pid, 'forked': forked}

    def unstarted(launches, *children):
        return bool(account(dict(enumerate((parent, *children))), {1: launches}))

    assert not unstarted([dict(popen, child_pid=2)], started(2))
    assert unstarted([dict(popen, child_pid=2)])
    assert unstarted([dict(popen, child_pid=2)], started(3)), 'another child does not explain this one'
    assert unstarted([dict(popen, child_pid=2)], started(2, forked=True)), 'a fork alone does not show its program'
    assert unstarted([dict(popen, child_pid=2), popen], started(2)), 'one START explains one launch'
    assert not unstarted([dict(popen, child_pid=2), popen], started(2), started(3))
    assert unstarted([{'kind': 'os.fork'}]) and unstarted([{'kind': 'os.fork'}], started(2))
    assert not unstarted([{'kind': 'os.fork'}], started(2, forked=True))
    assert unstarted([{'kind': 'os.exec'}]) and unstarted([{'kind': 'os.exec'}], started(2))
    assert not unstarted([{'kind': 'os.exec'}], started(1, parent_pid=0))
    assert unstarted(['unreadable launch'])
    assert not unstarted([dict(popen, argv=['python', '--version'])]), 'this command line runs no program'
    assert unstarted([dict(popen, argv=['python', 'program.py', '--version'])])


HIDDEN_CHILD_CASES = (
    test_killed_child_keeps_what_it_loaded,
    test_child_that_skips_its_exit_handlers_keeps_what_it_loaded,
    test_image_replacement_keeps_what_both_images_loaded,
    test_child_without_recorder_variables_is_observed,
    test_child_with_replaced_python_path_is_observed,
    test_child_behind_another_startup_module_is_observed,
    test_child_started_without_closing_descriptors_is_observed,
    test_isolated_child_is_observed_for_each_way_to_name_a_program,
    test_observed_child_sees_the_launch_its_caller_wrote,
    test_interpreter_without_coverage_is_observed,
    test_child_recorded_by_the_test_itself_is_recorded_twice,
    test_recorder_started_twice_in_one_process_observes_an_isolated_child,
    test_program_that_the_test_removed_is_not_a_gap,
    test_lost_or_unusable_journal_stays_incomplete,
    test_recorded_launch_does_not_access_evidence_files,
    test_journal_that_cannot_be_written_is_removed,
    test_child_that_still_runs_stays_incomplete,
    test_child_that_never_started_the_recorder_stays_incomplete,
)

if __name__ == '__main__':
    selected = set(sys.argv[1:])
    for case in HIDDEN_CHILD_CASES:
        if not selected or case.__name__ in selected:
            case()
            print(f'{case.__name__}: PASS')
