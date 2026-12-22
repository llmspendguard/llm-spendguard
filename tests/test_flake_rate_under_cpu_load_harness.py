"""The CPU load harness measures isolated script runs without treating flakes as a gate."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-flake-rate-under-cpu-load-harness-")

import errno
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import resource
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock


FLAKE_TEST_ROOT = Path(__file__).resolve().parent.parent
FLAKE_HARNESS_PATH = Path(os.environ.get(
    "FLAKE_HARNESS_UNDER_TEST", FLAKE_TEST_ROOT / "scripts" / "test" / "flake_rate_under_cpu_load.py",
))
FLAKE_FIXTURE_TOTAL = 6
FLAKE_FIXTURE_PARALLEL = 3
FLAKE_FIXTURE_BURNERS = 1
FLAKE_FIXTURE_PASS_SOURCE = "import os\nprint(os.environ['SPENDGUARD_HOME'])\n"
FLAKE_FIXTURE_FAIL_SOURCE = (
    "import os\n"
    "print(os.environ['SPENDGUARD_HOME'])\n"
    "if int(os.environ['FLAKE_RUN_INDEX']) % 2 == 0:\n"
    "    assert False, 'fixture failure'\n"
)
FLAKE_FIXTURE_FAILURE_LINE = 4
FLAKE_FD_SOFT_LIMIT = 64
FLAKE_FD_PARALLEL = 36
FLAKE_FD_SLEEP_SECONDS = 2
FLAKE_FD_DEEP_TREE_LIMIT = 16
FLAKE_FD_DEEP_TREE_DEPTH = 24
FLAKE_PROCESS_POLL_SECONDS = 0.05
FLAKE_EVENT_BACKSTOP_SECONDS = 300
FLAKE_READINESS_RELEASE = b'G'
FLAKE_READINESS_PUBLISHED = b'R'
FLAKE_TEST_GATE_DISABLE_ENV_NAME = 'GATE_DISABLE'
FLAKE_TEST_GATE_DISABLE_VALUE = '1'


class FlakeRateUnderCpuLoadHarnessTest(unittest.TestCase):
    def test_flake_child_ignores_inherited_gate_disable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = root / 'fixture.py'
            fixture.write_text('import os\nassert ' + repr(FLAKE_TEST_GATE_DISABLE_ENV_NAME) + ' not in os.environ\n')
            out_dir = root / 'out'
            environment = dict(os.environ, **{FLAKE_TEST_GATE_DISABLE_ENV_NAME: FLAKE_TEST_GATE_DISABLE_VALUE})
            result = subprocess.run(
                [sys.executable, str(FLAKE_HARNESS_PATH), '--test-file', str(fixture),
                 '--out-dir', str(out_dir), '--python', sys.executable],
                env=environment, capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads((out_dir / 'summary.json').read_text())['failed'], 0)

    def test_flake_synthetic_packages_do_not_enter_shard_coverage(self):
        from coverage import CoverageData
        sys.path.insert(0, str(FLAKE_TEST_ROOT))
        from scripts.test.test_dependency_recording import dependency_recording_environment
        with tempfile.TemporaryDirectory() as temporary:
            record_dir = Path(temporary) / 'records'
            environment = dependency_recording_environment(os.environ, record_dir)
            environment['COVERAGE_PROCESS_START'] = str(FLAKE_TEST_ROOT / '.coveragerc')
            environment['PYTHONPATH'] = os.pathsep.join((str(FLAKE_TEST_ROOT / 'tests'), environment['PYTHONPATH']))
            target = f'{Path(__file__).stem}.FlakeRateUnderCpuLoadHarnessTest.test_flake_source_import_and_interpreter_identity'
            subprocess.run([sys.executable, '-c', 'import spendguard; import unittest; unittest.main(module=None)', target], cwd=FLAKE_TEST_ROOT,
                           env=environment, check=True, capture_output=True, text=True)
            measured = set()
            for data_file in record_dir.glob('.coverage.*'):
                data = CoverageData(basename=str(data_file))
                data.read()
                measured.update(Path(name) for name in data.measured_files())
            expected = FLAKE_TEST_ROOT / 'src' / 'spendguard'
            self.assertTrue(any(path.is_relative_to(expected) for path in measured), 'real source coverage missing')
            foreign = sorted(str(path) for path in measured if not path.is_relative_to(expected))
            self.assertEqual(foreign, [], f'synthetic packages entered shard coverage: {foreign}')

    def test_flake_stdout_failure_marker_is_recorded(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = root / 'fixture.py'
            fixture.write_text("print('[FAIL] x')\n")
            out_dir = root / 'out'
            result = subprocess.run(
                [sys.executable, str(FLAKE_HARNESS_PATH), '--test-file', str(fixture),
                 '--out-dir', str(out_dir), '--python', sys.executable],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            summary = json.loads((out_dir / 'summary.json').read_text())
            self.assertEqual(summary['failed'], 1)

    def test_flake_high_inherited_descriptor_does_not_consume_capacity(self):
        program = '''import importlib.util, os, resource, sys
spec = importlib.util.spec_from_file_location("fd_probe", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
baseline = len([n for n in os.listdir(m.FLAKE_OPEN_FD_DIRECTORY) if n.isdigit() and os.path.exists(m.FLAKE_OPEN_FD_DIRECTORY + "/" + n)])
needed = max(m.FLAKE_LAUNCH_DESCRIPTORS + m.FLAKE_RESULTS_DESCRIPTORS, m.FLAKE_CLEANUP_DESCRIPTORS + m.FLAKE_RESULTS_DESCRIPTORS, m.FLAKE_CAPTURE_PROBE_DESCRIPTORS)
limit = baseline + needed
os.dup2(0, limit + needed)
resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
m.flake_require_descriptor_capacity()
'''
        result = subprocess.run([sys.executable, '-c', program, str(FLAKE_HARNESS_PATH)],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_flake_enumeration_unavailable_is_named(self):
        spec = importlib.util.spec_from_file_location('flake_unavailable_probe', FLAKE_HARNESS_PATH)
        harness = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(harness)
        with mock.patch.object(harness.os, 'listdir', side_effect=FileNotFoundError):
            with self.assertRaisesRegex(ValueError, 'open-descriptor count cannot be determined'):
                harness.flake_require_descriptor_capacity()

    def test_flake_run_setup_failure_removes_run_directory(self):
        spec = importlib.util.spec_from_file_location('flake_setup_probe', FLAKE_HARNESS_PATH)
        harness = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(harness)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = mock.Mock(keep_work=False)
            with mock.patch.object(Path, 'mkdir', side_effect=OSError('setup failure')):
                with self.assertRaises(OSError):
                    harness.flake_measure_one(0, args, root, root, {}, set(), threading.Lock(), threading.Event())
            self.assertEqual(list(root.iterdir()), [])

    def test_flake_import_probe_failure_removes_work_directory(self):
        spec = importlib.util.spec_from_file_location('flake_import_failure_probe', FLAKE_HARNESS_PATH)
        harness = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(harness)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = mock.Mock(test_file=root / 'fixture', out_dir=root / 'output', source_root=root,
                             pythonpath_root=root, python=sys.executable, keep_work=False)
            with mock.patch.object(harness, 'flake_import_location', side_effect=ValueError('probe failure')):
                with self.assertRaises(ValueError):
                    harness.flake_measure_under_load(args)
            self.assertFalse((args.out_dir / 'work').exists())

    def test_flake_admission_allows_cleanup_and_launch_together(self):
        spec = importlib.util.spec_from_file_location('flake_budget_probe', FLAKE_HARNESS_PATH)
        harness = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(harness)
        budget = harness.FlakeDescriptorBudget(harness.FLAKE_CLEANUP_DESCRIPTORS + harness.FLAKE_LAUNCH_DESCRIPTORS)
        with budget.reserve(harness.FLAKE_CLEANUP_DESCRIPTORS):
            with budget.reserve(harness.FLAKE_LAUNCH_DESCRIPTORS):
                self.assertEqual(budget.available, 0)

    def test_flake_cleanup_admission_does_not_serialize_launch(self):
        spec = importlib.util.spec_from_file_location('flake_overlap_probe', FLAKE_HARNESS_PATH)
        harness = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(harness)
        for capacity in (harness.FLAKE_CLEANUP_DESCRIPTORS + harness.FLAKE_LAUNCH_DESCRIPTORS,
                         max(harness.FLAKE_CLEANUP_DESCRIPTORS, harness.FLAKE_LAUNCH_DESCRIPTORS)):
            with self.subTest(capacity=capacity), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                fixture = root / 'fixture.py'
                fixture.write_text('pass\n')
                args = mock.Mock(python=sys.executable, source_root=root, timeout=None,
                                 keep_work=False, out_dir=root)
                budget = harness.FlakeDescriptorBudget(capacity)
                cleaning, release, launched, waiting = (threading.Event() for _ in range(4))
                original_remove, original_popen = harness.flake_remove_run_tree, harness.subprocess.Popen
                original_wait = budget.condition.wait

                def held_cleanup(path, cleaning=cleaning, release=release, original_remove=original_remove):
                    if not cleaning.is_set():
                        cleaning.set()
                        if not release.wait(FLAKE_EVENT_BACKSTOP_SECONDS):
                            raise AssertionError('cleanup release backstop')
                    original_remove(path)

                def observed_wait(*args, waiting=waiting, original_wait=original_wait, **kwargs):
                    waiting.set()
                    return original_wait(*args, **kwargs)

                def observed_popen(*args, original_popen=original_popen, launched=launched, **kwargs):
                    child = original_popen(*args, **kwargs)
                    launched.set()
                    return child

                lock, active, stop = threading.Lock(), set(), threading.Event()
                with (mock.patch.object(harness, 'flake_remove_run_tree', held_cleanup),
                      mock.patch.object(budget.condition, 'wait', observed_wait),
                      ThreadPoolExecutor(max_workers=2) as pool):
                    first = pool.submit(harness.flake_measure_one, 0, args, fixture, root,
                                        os.environ.copy(), active, lock, stop, budget)
                    try:
                        self.assertTrue(cleaning.wait(FLAKE_EVENT_BACKSTOP_SECONDS))
                        with mock.patch.object(harness.subprocess, 'Popen', observed_popen):
                            second = pool.submit(harness.flake_measure_one, 1, args, fixture, root,
                                                 os.environ.copy(), active, lock, stop, budget)
                            if capacity >= harness.FLAKE_CLEANUP_DESCRIPTORS + harness.FLAKE_LAUNCH_DESCRIPTORS:
                                self.assertTrue(launched.wait(FLAKE_EVENT_BACKSTOP_SECONDS))
                                self.assertFalse(release.is_set())
                            else:
                                self.assertTrue(waiting.wait(FLAKE_EVENT_BACKSTOP_SECONDS))
                                self.assertFalse(launched.is_set())
                            release.set()
                            self.assertEqual(second.result(timeout=FLAKE_EVENT_BACKSTOP_SECONDS)['exit_code'], 0)
                        self.assertEqual(first.result(timeout=FLAKE_EVENT_BACKSTOP_SECONDS)['exit_code'], 0)
                    finally:
                        release.set()

    def test_flake_real_children_reach_requested_parallelism(self):
        spec = importlib.util.spec_from_file_location('flake_real_parallel_probe', FLAKE_HARNESS_PATH)
        harness = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(harness)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture, release = root / 'fixture.py', root / 'release'
            fixture.write_text('import os, pathlib, time\n'
                               'release = pathlib.Path(os.environ["FLAKE_TEST_RELEASE"])\n'
                               f'while not release.exists(): time.sleep({FLAKE_PROCESS_POLL_SECONDS})\n')
            env = os.environ.copy()
            env['FLAKE_TEST_RELEASE'] = str(release)
            args = mock.Mock(python=sys.executable, source_root=root, timeout=None,
                             keep_work=False, out_dir=root)
            budget = harness.FlakeDescriptorBudget(FLAKE_FIXTURE_PARALLEL * harness.FLAKE_LAUNCH_DESCRIPTORS)
            active, lock, stop, started = set(), threading.Lock(), threading.Event(), threading.Event()
            original_popen = harness.subprocess.Popen
            children = []

            def observe_real_popen(*args, **kwargs):
                child = original_popen(*args, **kwargs)
                children.append(child)
                if len(children) == FLAKE_FIXTURE_PARALLEL:
                    started.set()
                return child

            with (mock.patch.object(harness.subprocess, 'Popen', observe_real_popen),
                  ThreadPoolExecutor(max_workers=FLAKE_FIXTURE_PARALLEL) as pool):
                futures = [pool.submit(harness.flake_measure_one, i, args, fixture, root, env,
                                       active, lock, stop, budget) for i in range(FLAKE_FIXTURE_PARALLEL)]
                try:
                    self.assertTrue(started.wait(FLAKE_EVENT_BACKSTOP_SECONDS))
                    self.assertEqual(sum(child.poll() is None for child in children), FLAKE_FIXTURE_PARALLEL)
                finally:
                    release.touch()
                for future in futures:
                    self.assertEqual(future.result(timeout=FLAKE_EVENT_BACKSTOP_SECONDS)['exit_code'], 0)

    def test_flake_cleanup_deep_tree_under_fd_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = root / "deep.py"
            fixture.write_text(
                "from pathlib import Path\nimport os\n"
                "path = Path(os.environ['SPENDGUARD_HOME'])\n"
                f"for _ in range({FLAKE_FD_DEEP_TREE_DEPTH}):\n"
                " path = path / 'd'\n path.mkdir()\n"
            )

            def lower_deep_tree_limit():
                resource.setrlimit(resource.RLIMIT_NOFILE,
                                   (FLAKE_FD_DEEP_TREE_LIMIT, FLAKE_FD_DEEP_TREE_LIMIT))

            completed = subprocess.run(
                [sys.executable, str(FLAKE_HARNESS_PATH), "--test-file", str(fixture),
                 "--out-dir", str(root / "output")], preexec_fn=lower_deep_tree_limit,
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_flake_descriptor_floor_has_named_error(self):
        program = (
            "import importlib.util, resource, sys\n"
            "spec = importlib.util.spec_from_file_location('flake_floor_probe', sys.argv[1])\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "resource.setrlimit(resource.RLIMIT_NOFILE, (0, 0))\n"
            "module.flake_require_descriptor_capacity()\n"
        )
        result = subprocess.run([sys.executable, "-c", program, str(FLAKE_HARNESS_PATH)],
                                capture_output=True, text=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("descriptor limit cannot admit one run", result.stderr)
        self.assertIn("ValueError", result.stderr)

    def test_flake_running_children_preserve_parallelism(self):
        spec = importlib.util.spec_from_file_location("flake_parallel_probe", FLAKE_HARNESS_PATH)
        harness_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(harness_module)
        all_started = threading.Barrier(FLAKE_FIXTURE_PARALLEL, timeout=FLAKE_EVENT_BACKSTOP_SECONDS)
        observed = []

        class ObservedChild:
            returncode = 0

            def wait(self, timeout=None):
                observed.append(self)
                all_started.wait()

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = root / "fixture.py"
            fixture.write_text("pass\n")
            args = mock.Mock(python=sys.executable, source_root=root, timeout=None,
                             keep_work=False, out_dir=root)
            lock = threading.Lock()
            with (mock.patch.object(harness_module.subprocess, "Popen", side_effect=lambda *a, **k: ObservedChild()),
                  mock.patch.object(harness_module, "flake_stop_process"),
                  ThreadPoolExecutor(max_workers=FLAKE_FIXTURE_PARALLEL) as pool):
                futures = [pool.submit(harness_module.flake_measure_one, index, args, fixture, root,
                                       os.environ.copy(), set(), lock, threading.Event())
                           for index in range(FLAKE_FIXTURE_PARALLEL)]
                for future in futures:
                    self.assertEqual(future.result()["exit_code"], 0)
        self.assertEqual(len(observed), FLAKE_FIXTURE_PARALLEL)

    def test_flake_logs_open_only_after_launch_lock(self):
        spec = importlib.util.spec_from_file_location("flake_harness_probe", FLAKE_HARNESS_PATH)
        harness_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(harness_module)
        attempted = threading.Event()
        lock = threading.Lock()
        lock.acquire()

        class ObservedLaunchLock:
            def __enter__(self):
                attempted.set()
                lock.acquire()

            def __exit__(self, *_args):
                lock.release()

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = root / "fixture.py"
            fixture.write_text("pass\n")
            args = mock.Mock(python=sys.executable, source_root=root, timeout=None,
                             keep_work=False, out_dir=root)
            opened = []
            original_open = Path.open

            def observed_log_open(path, *args, **kwargs):
                if args and args[0] == "wb":
                    opened.append(path)
                return original_open(path, *args, **kwargs)

            with mock.patch.object(Path, "open", observed_log_open):
                worker = threading.Thread(target=harness_module.flake_measure_one,
                    args=(0, args, fixture, root, os.environ.copy(), set(),
                          ObservedLaunchLock(), threading.Event()))
                worker.start()
                try:
                    self.assertTrue(attempted.wait(FLAKE_EVENT_BACKSTOP_SECONDS))
                    self.assertEqual(opened, [], "logs opened before launch admission")
                finally:
                    lock.release()
                    worker.join()

    def test_flake_parallel_runs_fit_below_fd_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = root / "sleeping.py"
            fixture.write_text(f"import time\ntime.sleep({FLAKE_FD_SLEEP_SECONDS})\n")

            def lower_fd_limit():
                resource.setrlimit(resource.RLIMIT_NOFILE,
                                   (FLAKE_FD_SOFT_LIMIT, FLAKE_FD_SOFT_LIMIT))

            completed = subprocess.run(
                [sys.executable, str(FLAKE_HARNESS_PATH), "--test-file", str(fixture),
                 "--total", str(FLAKE_FD_PARALLEL), "--parallel", str(FLAKE_FD_PARALLEL),
                 "--out-dir", str(root / "output")],
                preexec_fn=lower_fd_limit, capture_output=True, text=True, check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            summary = json.loads((root / "output" / "summary.json").read_text())
            self.assertEqual(summary["passed"], FLAKE_FD_PARALLEL)

    def test_flake_source_import_and_interpreter_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_root = root / "checkout"
            package = source_root / "src" / "spendguard"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("")
            fixture = root / "imports.py"
            fixture.write_text("import spendguard\nprint(spendguard.__file__)\n")
            output = root / "output"
            command = [sys.executable, str(FLAKE_HARNESS_PATH), "--test-file", str(fixture),
                       "--out-dir", str(output), "--source-root", str(source_root),
                       "--python", sys.executable]
            completed = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            summary = json.loads((output / "summary.json").read_text())
            self.assertEqual(summary["imported_spendguard"], str((package / "__init__.py").resolve()))
            self.assertTrue(summary["import_matches_source"])
            self.assertEqual(summary["interpreter"], os.path.abspath(sys.executable))
            self.assertEqual(summary["parameters"]["pythonpath_root"], str(package.parent.resolve()))
            outside = root / "outside"
            outside_package = outside / "spendguard"
            outside_package.mkdir(parents=True)
            (outside_package / "__init__.py").write_text("")
            mismatch_output = root / "mismatch-output"
            mismatch_command = [str(mismatch_output) if part == str(output) else part
                                for part in command]
            completed = subprocess.run(mismatch_command + ["--pythonpath-root", str(outside)],
                                       capture_output=True, text=True, check=False)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            mismatch = json.loads((mismatch_output / "summary.json").read_text())
            self.assertFalse(mismatch["import_matches_source"])
            self.assertEqual(mismatch["imported_spendguard"],
                             str((outside_package / "__init__.py").resolve()))
            self.assertIn("WARNING: imported spendguard", completed.stdout)

    def test_flake_sigterm_waits_for_published_child_pid(self):
        original_directory = tempfile.TemporaryDirectory

        def directory_with_empty_marker(*args, **kwargs):
            directory = original_directory(*args, **kwargs)
            (Path(directory.name) / "child-pid").touch()
            return directory

        with mock.patch.object(tempfile, "TemporaryDirectory", side_effect=directory_with_empty_marker):
            self.test_flake_sigterm_stops_burner_and_child_group()

    def test_flake_sigterm_stops_burner_and_child_group(self):
        with tempfile.TemporaryDirectory() as temporary, socket.socket() as readiness:
            root = Path(temporary)
            marker = root / "child-pid"
            fixture_pid_marker = root / "fixture-pid"
            fixture = root / "long_running.py"
            readiness.bind((socket.inet_ntoa(socket.INADDR_LOOPBACK.to_bytes(4, 'big')), 0))
            readiness.listen()
            readiness.settimeout(FLAKE_EVENT_BACKSTOP_SECONDS)
            fixture.write_text(
                "import os, pathlib, socket, subprocess, sys, threading\n"
                f"connection = socket.create_connection({readiness.getsockname()!r}, {FLAKE_EVENT_BACKSTOP_SECONDS!r})\n"
                f"assert connection.recv(1) == {FLAKE_READINESS_RELEASE!r}\n"
                f"fixture_marker = pathlib.Path({str(fixture_pid_marker)!r})\n"
                "fixture_temp = fixture_marker.with_suffix('.tmp')\n"
                "fixture_temp.write_text(str(os.getpid()))\n"
                "fixture_temp.replace(fixture_marker)\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import threading; threading.Event().wait()'])\n"
                f"marker = pathlib.Path({str(marker)!r})\n"
                "marker_temp = marker.with_suffix('.tmp')\n"
                "marker_temp.write_text(str(child.pid))\n"
                "marker_temp.replace(marker)\n"
                f"connection.sendall({FLAKE_READINESS_PUBLISHED!r})\n"
                "connection.close()\n"
                "threading.Event().wait()\n"
            )
            harness = subprocess.Popen(
                [sys.executable, str(FLAKE_HARNESS_PATH), "--test-file", str(fixture),
                 "--total", "1", "--burners", "1", "--out-dir", str(root / "output")],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                try:
                    connection, _ = readiness.accept()
                    with connection:
                        connection.settimeout(FLAKE_EVENT_BACKSTOP_SECONDS)
                        self.assertFalse(marker.exists() and marker.read_text(), 'PID published before reader')
                        connection.sendall(FLAKE_READINESS_RELEASE)
                        self.assertEqual(connection.recv(1), FLAKE_READINESS_PUBLISHED, 'fixture readiness signal missing')
                except TimeoutError as error:
                    self.fail(f'fixture PID publication timed out: {error}')
                fixture_pid = int(fixture_pid_marker.read_text())
                grandchild = int(marker.read_text())
                burners = json.loads((root / "output" / "burner_pids.json").read_text())
                self.assertTrue(burners)
                harness.send_signal(signal.SIGTERM)
                harness.communicate(timeout=FLAKE_EVENT_BACKSTOP_SECONDS)
                self.assertNotEqual(harness.returncode, 0)
                for pid in [*burners, fixture_pid]:
                    with self.assertRaises(OSError) as stopped:
                        os.kill(pid, 0)
                    self.assertEqual(stopped.exception.errno, errno.ESRCH)
                with self.assertRaises(OSError) as stopped:
                    os.kill(grandchild, 0)
                self.assertEqual(stopped.exception.errno, errno.ESRCH)
            finally:
                if harness.poll() is None:
                    harness.kill()
                    harness.communicate()

    def test_flake_measurement_isolated_and_cleanup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for fixture_source, expected_failed in (
                (FLAKE_FIXTURE_PASS_SOURCE, 0),
                (FLAKE_FIXTURE_FAIL_SOURCE, FLAKE_FIXTURE_TOTAL // 2),
            ):
                fixture = root / f"fixture-{expected_failed}.py"
                fixture.write_text(fixture_source)
                out_dir = root / f"out-{expected_failed}"
                command = [sys.executable, str(FLAKE_HARNESS_PATH), "--test-file", str(fixture),
                     "--total", str(FLAKE_FIXTURE_TOTAL), "--parallel", str(FLAKE_FIXTURE_PARALLEL),
                     "--burners", str(FLAKE_FIXTURE_BURNERS), "--out-dir", str(out_dir),
                     "--python", sys.executable]
                if expected_failed == 0:
                    command.append("--keep-work")
                completed = subprocess.run(
                    command,
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                summary = json.loads((out_dir / "summary.json").read_text())
                rows = [json.loads(line) for line in (out_dir / "runs.jsonl").read_text().splitlines()]
                self.assertEqual(summary["total"], FLAKE_FIXTURE_TOTAL)
                self.assertEqual(summary["passed"], FLAKE_FIXTURE_TOTAL - expected_failed)
                self.assertEqual(summary["failed"], expected_failed)
                self.assertEqual(summary["timed_out"], 0)
                self.assertEqual(len(rows), FLAKE_FIXTURE_TOTAL)
                self.assertEqual(len({row["spendguard_home"] for row in rows}), FLAKE_FIXTURE_TOTAL)
                if expected_failed == 0:
                    seen_homes = {Path(row["spendguard_home"]).parent.joinpath("stdout")
                                  .read_text().strip() for row in rows}
                    self.assertEqual(seen_homes, {row["spendguard_home"] for row in rows})
                else:
                    self.assertFalse((out_dir / "work").exists())
                if expected_failed:
                    location = f"{fixture.resolve()}:{FLAKE_FIXTURE_FAILURE_LINE}"
                    self.assertEqual(summary["failures_by_location"], {location: expected_failed})
                    for row in rows:
                        if row["exit_code"]:
                            self.assertEqual(row["failure_location"], location)
                            self.assertIn("AssertionError", Path(row["stderr"]).read_text())
                for pid in summary["burner_pids"]:
                    with self.assertRaises(OSError) as stopped:
                        os.kill(pid, 0)
                    self.assertEqual(stopped.exception.errno, errno.ESRCH)

    def test_flake_compare_and_bad_argument_exit_codes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "first.json"
            second = root / "second.json"
            first.write_text(json.dumps({"total": 2, "failed": 2}))
            second.write_text(json.dumps({"total": 2, "failed": 0}))
            compared = subprocess.run(
                [sys.executable, str(FLAKE_HARNESS_PATH), "--compare", str(first), str(second)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(compared.returncode, 0, compared.stderr)
            result = json.loads(compared.stdout)
            self.assertAlmostEqual(result["a_rate"], 1)
            self.assertAlmostEqual(result["b_rate"], 0)
            self.assertAlmostEqual(result["fisher_two_sided_p"], 1 / 3)
            missing = subprocess.run(
                [sys.executable, str(FLAKE_HARNESS_PATH), "--test-file", str(root / "missing.py"),
                 "--out-dir", str(root / "missing-out")],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(missing.returncode, 0)


if __name__ == "__main__":
    unittest.main()
