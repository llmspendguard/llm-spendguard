"""Cross-process proofs for the host-wide test subprocess budget."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-host-test-subprocess-slots-')
import fcntl
import json
import os
import shutil
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock

from _private_module_time import private_module_time

PIN_TESTS_ROOT = Path(__file__).resolve().parent
PIN_RUNNER_SCRIPT = PIN_TESTS_ROOT / "test_runner.py"
PIN_BOOTSTRAP_DEADLINE_S = 45
PIN_POLL_INTERVAL_S = 0.05
PIN_HOLD_VALUE = "hold"
PIN_RELEASE_NAME = "release"
PIN_CLOCK_ADVANCE_S = 100
PIN_READ_ONLY_DIRECTORY_MODE = 0o500
PIN_WRITABLE_DIRECTORY_MODE = 0o700
PIN_CAPACITY = 2
PIN_SINGLE_SLOT_CAPACITY = 1
PIN_TIMEOUT_PROBE_WORKER = "timeout-probe"
PIN_WORKER_COUNT = 4
PIN_NESTED_COUNT = 2
PIN_SUITE_FILE_COUNT = 3
PIN_TESTS_OVERRIDE_ENV = "HOST_SLOT_PIN_TESTS_ROOT"
PIN_REPOSITORY_ENV = "HOST_SLOT_PIN_REPOSITORY_ROOT"
PIN_CHILD_SOURCE = '''import os
from pathlib import Path
import time
root = Path(os.environ["HOST_SLOT_PIN_DIRECTORY"])
(root / (os.environ["HOST_SLOT_PIN_ID"] + ".started")).touch()
while os.environ["HOST_SLOT_PIN_HOLD"] == "hold" and not (root / "release").exists():
    time.sleep(0.05)
(root / (os.environ["HOST_SLOT_PIN_ID"] + ".ended")).touch()
print(os.environ["HOST_SLOT_PIN_ID"])
'''


def await_host_slot_pin(predicate, message):
    deadline = time.monotonic() + PIN_BOOTSTRAP_DEADLINE_S
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(PIN_POLL_INTERVAL_S)
    raise AssertionError(message)


def host_slot_pin_worker(kind, script, result):
    sys.path.insert(0, str(PIN_TESTS_ROOT))
    sys.path.insert(0, str(PIN_TESTS_ROOT.parent))
    from scripts.test import chunked_suite
    chunked_suite.TESTS = Path(os.environ[PIN_TESTS_OVERRIDE_ENV])
    if os.environ.get("HOST_SLOT_PIN_ACCOUNT_HOME"):
        from types import SimpleNamespace
        pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=os.environ["HOST_SLOT_PIN_ACCOUNT_HOME"])
    if kind == "pytest":
        import test_runner
    Path(result + ".ready").touch()
    if kind == "chunked":
        verdict = chunked_suite._run_one(script, 1.0)
    elif kind == "timed":
        from unittest.mock import patch
        clock_marker = Path(os.environ["HOST_SLOT_PIN_DIRECTORY"]) / "clock-advanced"
        with patch.object(chunked_suite, "time", private_module_time(
                chunked_suite, perf_counter=Mock(side_effect=lambda: PIN_CLOCK_ADVANCE_S if clock_marker.exists() else 0))):
            verdict = chunked_suite._chunked_timed_file(script, 1.0)
    else:
        try:
            test_runner.test_script(script, 1.0)
            verdict = (0, "", "")
        except Exception as error:
            verdict = (1, "", repr(error))
    Path(result).write_text(json.dumps(verdict))


def host_slot_pin_suite_worker(files):
    from types import SimpleNamespace
    from unittest.mock import patch
    sys.path.insert(0, str(PIN_TESTS_ROOT.parent))
    from scripts.test import chunked_suite
    chunked_suite.TESTS = Path(os.environ[PIN_TESTS_OVERRIDE_ENV])
    with (patch.object(chunked_suite, "_test_files", return_value=json.loads(files)),
          patch.object(chunked_suite, "defined_case_reachability_failures", return_value={}),
          patch.object(chunked_suite, "measure_isolated_runner_budget_scale", return_value=(None, 1.0)),
          patch.object(chunked_suite.subprocess, "run", return_value=SimpleNamespace(returncode=0)),
          patch.object(chunked_suite, "run_chunked_chaos_stage", return_value=0),
          patch.object(chunked_suite, "_chunked_manifest_payload"),
          patch.object(chunked_suite, "_chunked_write_owned_duration_cache")):
        raise SystemExit(chunked_suite.main(["--max-parallel", str(PIN_SUITE_FILE_COUNT)]))


class HostTestSubprocessSlotPins(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        # The pytest runner adds longer scratch prefixes than chunked_suite does.
        # Select a short system temp root so its Unix sockets also fit on macOS.
        temp_roots = (Path(path).resolve() for path in tempfile._candidate_tempdir_list())
        short_root = min((path for path in temp_roots if path.is_dir() and os.access(path, os.W_OK)),
                         key=lambda path: len(os.fsencode(path)))
        self.gate_scratch = tempfile.TemporaryDirectory(dir=short_root)
        self.root = Path(self.scratch.name)
        self.cache = self.root / "cache"
        shutil.copytree(os.environ["TIKTOKEN_CACHE_DIR"], self.cache, ignore=shutil.ignore_patterns("*.lock"))
        self.child = self.root / "pin_child.py"
        self.child.write_text(PIN_CHILD_SOURCE)
        self.workers = []

    def tearDown(self):
        (self.root / PIN_RELEASE_NAME).touch()
        for process in self.workers:
            if process.poll() is None:
                try:
                    process.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        self.scratch.cleanup()
        self.gate_scratch.cleanup()

    def launch_pin_worker(self, identifier, kind="chunked", hold=True, capacity=PIN_CAPACITY,
                          script=None, account_home=False, marker=None, pool_directory=None, tests_root=None):
        env = os.environ.copy()
        env.pop("CI", None)
        env.update({"HOME": str(self.root), "SPENDGUARD_HOME": str(self.root / "state"),
                    "TIKTOKEN_CACHE_DIR": str(self.cache),
                    "SPENDGUARD_GATE_TMPDIR_BASE": self.gate_scratch.name,
                    "SPENDGUARD_TEST_HOST_SLOT_DIRECTORY": str(self.root / "pool"),
                    "SPENDGUARD_TEST_HOST_SLOTS": str(capacity),
                    "HOST_SLOT_PIN_DIRECTORY": str(self.root), "HOST_SLOT_PIN_ID": identifier,
                    PIN_TESTS_OVERRIDE_ENV: str(tests_root or self.root),
                    PIN_REPOSITORY_ENV: str(PIN_TESTS_ROOT.parent),
                    "HOST_SLOT_PIN_HOLD": PIN_HOLD_VALUE if hold else "release"})
        env.pop("SPENDGUARD_TEST_INHERITED_SLOT", None)
        if marker is not None:
            env["SPENDGUARD_TEST_INHERITED_SLOT"] = str(marker)
        if pool_directory is not None:
            env["SPENDGUARD_TEST_HOST_SLOT_DIRECTORY"] = str(pool_directory)
        env.update({"HOST_SLOT_PIN_NESTED_COUNT": str(PIN_NESTED_COUNT),
                    "HOST_SLOT_PIN_POLL_INTERVAL": str(PIN_POLL_INTERVAL_S)})
        if account_home:
            env.pop("SPENDGUARD_TEST_HOST_SLOT_DIRECTORY")
            env.update({"HOME": str(self.root / (identifier + "-home")),
                        "SPENDGUARD_HOME": str(self.root / (identifier + "-state")),
                        "TMPDIR": str(self.root / (identifier + "-tmp")),
                        "HOST_SLOT_PIN_ACCOUNT_HOME": str(self.root / "account")})
            Path(env["TMPDIR"]).mkdir()
        result = self.root / (identifier + ".result")
        with (self.root / (identifier + ".stderr")).open("w") as errors:
            process = subprocess.Popen([sys.executable, __file__, "worker", kind, str(script or self.child), str(result)],
                                       env=env, stdout=subprocess.DEVNULL, stderr=errors)
        self.workers.append(process)
        return process, result

    def await_pin_waiter(self, identifier):
        errors = self.root / (identifier + ".stderr")
        await_host_slot_pin(lambda: errors.exists() and "[test slots] waiting" in errors.read_text(),
                            "waiter did not report contention")

    def test_host_slot_pin_timeout_probe_inherits_the_only_slot(self):
        sys.path.insert(0, str(PIN_TESTS_ROOT.parent))
        from scripts.test import chunked_suite

        worker, result = self.launch_pin_worker(
            PIN_TIMEOUT_PROBE_WORKER, capacity=PIN_SINGLE_SLOT_CAPACITY,
            script=PIN_RUNNER_SCRIPT, tests_root=PIN_TESTS_ROOT)
        # This worker runs an entire nested test file, including the runner's
        # timeout cleanup, after its own interpreter and slot bootstrap.
        deadline = (PIN_BOOTSTRAP_DEADLINE_S + chunked_suite.FILE_BUDGET_S
                    + chunked_suite.TIMEOUT_DUMP_GRACE_S + chunked_suite.TIMEOUT_KILL_GRACE_S)
        self.assertEqual(worker.wait(timeout=deadline), os.EX_OK)
        verdict = json.loads(result.read_text())
        self.assertEqual(verdict[0], os.EX_OK, verdict[1] + verdict[2])

    def test_host_slot_pin_probe_wait_covers_nested_file_budget(self):
        from unittest.mock import Mock, patch
        sys.path.insert(0, str(PIN_TESTS_ROOT.parent))
        from scripts.test import chunked_suite

        worker = Mock()
        worker.wait.return_value = os.EX_OK
        result = self.root / "probe-budget.result"
        result.write_text(json.dumps([os.EX_OK, "", ""]))
        with patch.object(self, "launch_pin_worker", return_value=(worker, result)):
            self.test_host_slot_pin_timeout_probe_inherits_the_only_slot()
        self.assertGreaterEqual(worker.wait.call_args.kwargs["timeout"],
                                PIN_BOOTSTRAP_DEADLINE_S + chunked_suite.FILE_BUDGET_S
                                + chunked_suite.TIMEOUT_DUMP_GRACE_S + chunked_suite.TIMEOUT_KILL_GRACE_S)

    def test_host_slot_pin_stale_marker_acquires_a_real_slot(self):
        pool = self.root / "pool"
        pool.mkdir()
        slot = pool / "slot-0.lock"
        slot.touch()
        owner, result = self.launch_pin_worker("stale", capacity=1, marker=slot)
        await_host_slot_pin(lambda: (self.root / "stale.started").exists() or result.exists(),
                            "stale marker worker failed to start")
        with slot.open("r+") as stream:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (self.root / PIN_RELEASE_NAME).touch()
        self.assertEqual(owner.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)

    def test_host_slot_pin_nested_descendant_retains_slot_after_runners_die(self):
        nested = self.root / "nested_lifetime.py"
        nested.write_text("""import os
from pathlib import Path
import sys
sys.path.insert(0, os.environ['HOST_SLOT_PIN_REPOSITORY_ROOT'])
from scripts.test import chunked_suite
chunked_suite.TESTS = Path(os.environ['HOST_SLOT_PIN_TESTS_ROOT'])
root = Path(os.environ['HOST_SLOT_PIN_DIRECTORY'])
(root / 'nested.pid').write_text(str(os.getpid()))
chunked_suite._run_one(str(root / 'nested_lifetime_leaf.py'), 1.0)
""")
        (self.root / "nested_lifetime_leaf.py").write_text(PIN_CHILD_SOURCE)
        owner, result = self.launch_pin_worker("nested-owner", capacity=1, script=nested)
        await_host_slot_pin(lambda: (self.root / "nested-owner.started").exists() or result.exists(),
                            "nested leaf failed to start")
        self.assertTrue((self.root / "nested-owner.started").exists())
        os.kill(int((self.root / "nested.pid").read_text()), __import__('signal').SIGKILL)
        owner.kill()
        owner.wait()
        waiter, waiter_result = self.launch_pin_worker("waiter", capacity=1)
        waiter_errors = self.root / "waiter.stderr"
        await_host_slot_pin(lambda: (self.root / "waiter.started").exists() or
                            (waiter_errors.exists() and "[test slots] waiting" in waiter_errors.read_text()),
                            "waiter did not start or report contention")
        self.assertFalse((self.root / "waiter.started").exists())
        (self.root / PIN_RELEASE_NAME).touch()
        self.assertEqual(waiter.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)
        self.assertTrue((self.root / "nested-owner.ended").exists())
        self.assertEqual(json.loads(waiter_result.read_text())[0], 0)

    def test_host_slot_pin_reports_background_holder_and_waiter_attribution(self):
        child = self.root / "background_holder.py"
        child.write_text("""import os
from pathlib import Path
import time
root = Path(os.environ['HOST_SLOT_PIN_DIRECTORY'])
if os.fork() == 0:
    for descriptor in (0, 1, 2):
        os.close(descriptor)
    (root / 'background.ready').touch()
    while not (root / 'release').exists():
        time.sleep(float(os.environ['HOST_SLOT_PIN_POLL_INTERVAL']))
    os._exit(0)
while not (root / 'background.ready').exists():
    time.sleep(float(os.environ['HOST_SLOT_PIN_POLL_INTERVAL']))
""")
        owner, result = self.launch_pin_worker("background", capacity=1, script=child)
        await_host_slot_pin(lambda: result.exists(), "background parent did not exit")
        self.assertEqual(owner.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)
        self.assertEqual(json.loads(result.read_text())[0], 0)
        errors = (self.root / "background.stderr").read_text()
        self.assertIn(child.name, errors)
        waiter, _ = self.launch_pin_worker("waiter", capacity=1)
        self.await_pin_waiter("waiter")
        self.assertIn(child.name, (self.root / "waiter.stderr").read_text())
        (self.root / PIN_RELEASE_NAME).touch()
        self.assertEqual(waiter.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)

    def test_host_slot_pin_unusable_pool_warns_and_runs_uncapped(self):
        obstacle = self.root / "not-a-directory"
        obstacle.touch()
        pool = obstacle / "pool"
        worker, result = self.launch_pin_worker("uncapped", hold=False, pool_directory=pool)
        self.assertEqual(worker.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)
        self.assertEqual(json.loads(result.read_text())[0], 0)
        errors = (self.root / "uncapped.stderr").read_text()
        self.assertIn(str(pool), errors)
        self.assertIn("uncapped", errors.lower())
        self.assertEqual(errors.lower().count("uncapped"), 1)

    def test_host_slot_pin_read_only_pool_warns_and_runs_uncapped(self):
        pool = self.root / "read-only-pool"
        pool.mkdir()
        pool.chmod(PIN_READ_ONLY_DIRECTORY_MODE)
        try:
            if os.access(pool, os.W_OK):
                self.skipTest("effective user can write to a read-only directory")
            worker, result = self.launch_pin_worker("readonly", hold=False, pool_directory=pool)
            self.assertEqual(worker.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)
            self.assertEqual(json.loads(result.read_text())[0], 0)
            errors = (self.root / "readonly.stderr").read_text()
            self.assertIn(str(pool), errors)
            self.assertEqual(errors.lower().count("uncapped"), 1)
        finally:
            pool.chmod(PIN_WRITABLE_DIRECTORY_MODE)

    def test_host_slot_pin_account_home_ignores_isolated_environment(self):
        self.launch_pin_worker("owner", capacity=1, account_home=True)
        await_host_slot_pin(lambda: (self.root / "owner.started").exists(), "owner failed to start")
        waiter, result = self.launch_pin_worker("waiter", capacity=1, account_home=True)
        await_host_slot_pin(lambda: Path(str(result) + ".ready").exists(), "waiter failed to initialize")
        self.await_pin_waiter("waiter")
        self.assertFalse((self.root / "waiter.started").exists())
        (self.root / PIN_RELEASE_NAME).touch()
        self.assertEqual(waiter.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)
        self.assertTrue((self.root / "owner.ended").exists())

    def test_host_slot_pin_nested_runner_shares_outer_slot(self):
        nested = self.root / "nested.py"
        nested.write_text('''import os\nfrom pathlib import Path\nfrom concurrent.futures import ThreadPoolExecutor\nimport sys\nsys.path.insert(0, os.environ['HOST_SLOT_PIN_REPOSITORY_ROOT'])\nfrom scripts.test import chunked_suite\nchunked_suite.TESTS = Path(os.environ['HOST_SLOT_PIN_TESTS_ROOT'])\nroot = Path(os.environ["HOST_SLOT_PIN_DIRECTORY"])\nos.environ["HOST_SLOT_PIN_EXPECTED_SLOT"] = os.environ["SPENDGUARD_TEST_INHERITED_SLOT"]\nchild = str(root / "nested_leaf.py")\nwith ThreadPoolExecutor(max_workers=int(os.environ["HOST_SLOT_PIN_NESTED_COUNT"])) as pool:\n    results = list(pool.map(lambda _: chunked_suite._run_one(child, 1.0), range(int(os.environ["HOST_SLOT_PIN_NESTED_COUNT"]))))\nassert all(result[0] == 0 for result in results), results\n(root / "nested.finished").touch()\nwhile not (root / "release").exists():\n    __import__("time").sleep(float(os.environ["HOST_SLOT_PIN_POLL_INTERVAL"]))\n''')
        (self.root / "nested_leaf.py").write_text(
            "import os\nassert os.environ['SPENDGUARD_TEST_INHERITED_SLOT'] == "
            "os.environ['HOST_SLOT_PIN_EXPECTED_SLOT']\n")
        owner, result = self.launch_pin_worker("owner", capacity=1, script=nested)
        await_host_slot_pin(lambda: (self.root / "nested.finished").exists() or result.exists(), "nested runner deadlocked")
        self.assertTrue((self.root / "nested.finished").exists(), result.read_text() if result.exists() else "")
        waiter, waiter_result = self.launch_pin_worker("waiter", capacity=1)
        await_host_slot_pin(lambda: Path(str(waiter_result) + ".ready").exists(), "waiter failed to initialize")
        self.await_pin_waiter("waiter")
        self.assertFalse((self.root / "waiter.started").exists())
        (self.root / PIN_RELEASE_NAME).touch()
        self.assertEqual(owner.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)
        self.assertEqual(json.loads(result.read_text())[0], 0)
        self.assertEqual(waiter.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)

    def test_host_slot_pin_two_chunked_suites_share_capacity(self):
        files = []
        for index in range(PIN_SUITE_FILE_COUNT):
            child = self.root / f"suite_{index}.py"
            child.write_text('''import fcntl\nimport os\nfrom pathlib import Path\nimport time\nroot = Path(os.environ["HOST_SLOT_PIN_DIRECTORY"])\nidentity = os.environ["HOST_SLOT_PIN_SUITE_ID"]\nwith (root / "events").open("a") as events:\n    fcntl.flock(events, fcntl.LOCK_EX)\n    events.write(f"start {identity}\\n")\n    events.flush()\n    fcntl.flock(events, fcntl.LOCK_UN)\n    while not (root / "release").exists():\n        time.sleep(float(os.environ["HOST_SLOT_PIN_POLL_INTERVAL"]))\n    fcntl.flock(events, fcntl.LOCK_EX)\n    events.write(f"end {identity}\\n")\n    events.flush()\n''')
            files.append(str(child))
        env = os.environ.copy()
        env.pop("SPENDGUARD_TEST_INHERITED_SLOT", None)
        env.update({"SPENDGUARD_TEST_HOST_SLOT_DIRECTORY": str(self.root / "pool"),
                    "TIKTOKEN_CACHE_DIR": str(self.cache),
                    "SPENDGUARD_GATE_TMPDIR_BASE": self.gate_scratch.name,
                    "SPENDGUARD_TEST_HOST_SLOTS": str(PIN_CAPACITY), "HOST_SLOT_PIN_DIRECTORY": str(self.root),
                    PIN_TESTS_OVERRIDE_ENV: str(self.root), PIN_REPOSITORY_ENV: str(PIN_TESTS_ROOT.parent),
                    "HOST_SLOT_PIN_POLL_INTERVAL": str(PIN_POLL_INTERVAL_S)})
        for index in range(PIN_CAPACITY):
            env["HOST_SLOT_PIN_SUITE_ID"] = str(index)
            env["HOME"] = str(self.root / f"suite-home-{index}")
            env["SPENDGUARD_HOME"] = str(self.root / f"suite-state-{index}")
            env["TMPDIR"] = str(self.root / f"suite-tmp-{index}")
            Path(env["TMPDIR"]).mkdir()
            self.workers.append(subprocess.Popen([sys.executable, __file__, "suite", json.dumps(files)], env=env,
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        events = self.root / "events"
        await_host_slot_pin(lambda: events.exists() and len(events.read_text().splitlines()) >= PIN_CAPACITY,
                            "suite children failed to start")
        (self.root / PIN_RELEASE_NAME).touch()
        for process in self.workers:
            self.assertEqual(process.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)
        active = peak = starts = 0
        identities = set()
        for line in events.read_text().splitlines():
            event, identity = line.split()
            identities.add(identity)
            active += 1 if event == "start" else -1
            starts += event == "start"
            peak = max(peak, active)
        self.assertEqual(starts, PIN_CAPACITY * PIN_SUITE_FILE_COUNT)
        self.assertEqual(identities, {str(index) for index in range(PIN_CAPACITY)})
        self.assertEqual(active, 0)
        self.assertEqual(peak, PIN_CAPACITY)

    def started_pin_count(self):
        return len(list(self.root.glob("*.started")))

    def test_host_slot_pin_caps_independent_mixed_runners(self):
        launched = [self.launch_pin_worker(str(index), "chunked" if index % 2 else "pytest")
                    for index in range(PIN_WORKER_COUNT)]
        await_host_slot_pin(lambda: all(Path(str(result) + ".ready").exists() for _, result in launched),
                            "workers failed to initialize")
        await_host_slot_pin(lambda: self.started_pin_count() >= PIN_CAPACITY, "children failed to start")
        for index in range(PIN_WORKER_COUNT):
            if not (self.root / f"{index}.started").exists():
                self.await_pin_waiter(str(index))
        self.assertEqual(self.started_pin_count(), PIN_CAPACITY)
        (self.root / PIN_RELEASE_NAME).touch()
        for process, result in launched:
            self.assertEqual(process.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)
            self.assertEqual(json.loads(result.read_text())[0], 0, result.read_text())
        self.assertEqual(self.started_pin_count(), PIN_WORKER_COUNT)

    def test_host_slot_pin_releases_killed_runner(self):
        owner, _ = self.launch_pin_worker("owner", capacity=1)
        await_host_slot_pin(lambda: (self.root / "owner.started").exists(), "owner failed to start")
        waiter, result = self.launch_pin_worker("waiter", capacity=1)
        await_host_slot_pin(lambda: Path(str(result) + ".ready").exists(), "waiter failed to initialize")
        self.await_pin_waiter("waiter")
        self.assertFalse((self.root / "waiter.started").exists())
        owner.kill()
        owner.wait()
        self.assertFalse((self.root / "waiter.started").exists(), "waiter started while orphaned child was alive")
        (self.root / PIN_RELEASE_NAME).touch()
        await_host_slot_pin(lambda: (self.root / "waiter.started").exists(), "killed owner retained slot")
        self.assertTrue((self.root / "owner.ended").exists(), "waiter started while orphaned child was alive")
        self.assertEqual(waiter.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)

    def test_host_slot_pin_duration_excludes_forced_wait(self):
        self.launch_pin_worker("owner", capacity=1)
        await_host_slot_pin(lambda: (self.root / "owner.started").exists(), "owner failed to start")
        waiter, result = self.launch_pin_worker("waiter", kind="timed", hold=False, capacity=1)
        self.await_pin_waiter("waiter")
        (self.root / "clock-advanced").touch()
        (self.root / PIN_RELEASE_NAME).touch()
        self.assertEqual(waiter.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)
        verdict, duration = json.loads(result.read_text())
        self.assertEqual(verdict[0], 0)
        self.assertEqual(duration, 0, "queue wait was included in file duration")

    def test_host_slot_pin_wait_is_outside_file_budget(self):
        self.launch_pin_worker("owner", capacity=1)
        await_host_slot_pin(lambda: (self.root / "owner.started").exists(), "owner failed to start")
        waiter, result = self.launch_pin_worker("waiter", kind="pytest", hold=False, capacity=1)
        self.await_pin_waiter("waiter")
        self.assertFalse((self.root / "waiter.started").exists())
        (self.root / PIN_RELEASE_NAME).touch()
        self.assertEqual(waiter.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)
        self.assertEqual(json.loads(result.read_text())[0], 0, result.read_text())

    def test_host_slot_pin_preserves_results_and_order_when_uncontended(self):
        def run_at_capacity(capacity):
            launched = [self.launch_pin_worker(f"{capacity}-{index}", hold=False, capacity=capacity)
                        for index in range(PIN_CAPACITY)]
            for process, _ in launched:
                self.assertEqual(process.wait(timeout=PIN_BOOTSTRAP_DEADLINE_S), 0)
            return [(json.loads(result.read_text())[0], json.loads(result.read_text())[1].strip().split("-")[-1])
                    for _, result in launched]
        expected = run_at_capacity(PIN_CAPACITY)
        actual = run_at_capacity(PIN_CAPACITY + 1)
        self.assertEqual(actual, expected)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "worker":
        host_slot_pin_worker(*sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "suite":
        host_slot_pin_suite_worker(sys.argv[2])
    else:
        unittest.main()
