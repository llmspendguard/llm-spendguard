#!/usr/bin/env python3
"""Measure a directly runnable test file under concurrent CPU contention."""

import argparse
from collections import Counter
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import errno
import json
import math
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from _runner_script_verdict import runner_script_failed  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.test.chunked_suite import _child_env  # noqa: E402
from _runner_budget_calibration import MIN_RUNNER_SCALE  # noqa: E402


FLAKE_DEFAULT_TOTAL = 1
FLAKE_DEFAULT_PARALLEL = 1
FLAKE_DEFAULT_BURNERS = 0
FLAKE_DEFAULT_INTERPRETER = sys.executable
FLAKE_RUN_INDEX_ENV = "FLAKE_RUN_INDEX"
FLAKE_TRACEBACK_FRAME = re.compile(r'^\s*File "(?P<file>.+)", line (?P<line>\d+)')
FLAKE_BURNER_PROGRAM = "while True: pass"
FLAKE_IMPORT_PROBE = "import spendguard; print(spendguard.__file__)"
# Two log files and the two ends of Popen's exec-error pipe at launch.
FLAKE_LAUNCH_DESCRIPTORS = 4
# The results stream may be open concurrently with launch.
FLAKE_RESULTS_DESCRIPTORS = 1
# Import and version probes use two capture pipes plus Popen's exec-error pipe.
FLAKE_CAPTURE_PROBE_DESCRIPTORS = 6
# Cleanup keeps the root, current directory, and one traversal/scandir descriptor.
FLAKE_CLEANUP_DESCRIPTORS = 3
# Copyfile opens a source and destination simultaneously; read_text opens one.
FLAKE_COPY_DESCRIPTORS = 2
FLAKE_READ_DESCRIPTORS = 1
FLAKE_OPEN_FD_DIRECTORY = "/dev/fd"
FLAKE_OPEN_FD_SOURCES = (FLAKE_OPEN_FD_DIRECTORY, "/proc/self/fd")


def flake_require_descriptor_capacity():
    soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    # listdir's own descriptor has closed by the time each candidate is checked.
    baseline = 0
    for source in FLAKE_OPEN_FD_SOURCES:
        try:
            candidates = os.listdir(source)
            break
        except OSError as exc:
            if exc.errno == errno.EMFILE:
                raise ValueError("descriptor limit cannot admit one run") from exc
    else:
        raise ValueError("open-descriptor count cannot be determined")
    for name in candidates:
        try:
            descriptor = int(name)
            if soft_limit != resource.RLIM_INFINITY and descriptor >= soft_limit:
                continue
            os.fstat(descriptor)
        except OSError:
            continue
        baseline += 1
    needed = max(FLAKE_LAUNCH_DESCRIPTORS + FLAKE_RESULTS_DESCRIPTORS,
                 FLAKE_CLEANUP_DESCRIPTORS + FLAKE_RESULTS_DESCRIPTORS,
                 FLAKE_CAPTURE_PROBE_DESCRIPTORS)
    if soft_limit != resource.RLIM_INFINITY and soft_limit - baseline < needed:
        raise ValueError("descriptor limit cannot admit one run")
    return None if soft_limit == resource.RLIM_INFINITY else soft_limit - baseline


class FlakeDescriptorBudget:
    def __init__(self, capacity):
        self.available = capacity
        self.condition = threading.Condition()

    @contextmanager
    def reserve(self, slots):
        with self.condition:
            self.condition.wait_for(lambda: self.available >= slots)
            self.available -= slots
        try:
            yield
        finally:
            with self.condition:
                self.available += slots
                self.condition.notify_all()


def flake_open_cleanup_directory(root_fd, components):
    current_fd = os.dup(root_fd)
    try:
        for component in components:
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                              dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except BaseException:
        os.close(current_fd)
        raise


def flake_remove_run_tree(path):
    """Remove a private run tree without retaining one descriptor per depth."""
    root_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        pending = [((), False)]
        while pending:
            components, visited = pending.pop()
            if visited:
                parent_fd = flake_open_cleanup_directory(root_fd, components[:-1])
                try:
                    os.rmdir(components[-1], dir_fd=parent_fd)
                finally:
                    os.close(parent_fd)
                continue
            directory_fd = flake_open_cleanup_directory(root_fd, components)
            try:
                with os.scandir(directory_fd) as entries:
                    names = [entry.name for entry in entries]
                if components:
                    pending.append((components, True))
                for name in names:
                    mode = os.stat(name, dir_fd=directory_fd, follow_symlinks=False).st_mode
                    if stat.S_ISDIR(mode):
                        pending.append(((*components, name), False))
                    else:
                        os.unlink(name, dir_fd=directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        os.close(root_fd)
    os.rmdir(path)


def flake_measurement_arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test-file", type=Path)
    parser.add_argument("--total", type=int, default=FLAKE_DEFAULT_TOTAL)
    parser.add_argument("--parallel", type=int, default=FLAKE_DEFAULT_PARALLEL)
    parser.add_argument("--burners", type=int, default=FLAKE_DEFAULT_BURNERS)
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--python", default=FLAKE_DEFAULT_INTERPRETER)
    parser.add_argument("--source-root", type=Path)
    parser.add_argument("--pythonpath-root", type=Path)
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--keep-work", action="store_true")
    parser.add_argument("--compare", nargs=2, metavar=("SUMMARY_A", "SUMMARY_B"), type=Path)
    args = parser.parse_args(argv)
    if args.compare:
        if any((args.test_file, args.out_dir, args.source_root, args.pythonpath_root, args.keep_work)):
            parser.error("--compare cannot be combined with measurement paths or --keep-work")
        return args
    if args.test_file is None or args.out_dir is None:
        parser.error("--test-file and --out-dir are required for measurement")
    if args.total <= 0 or args.parallel <= 0 or args.burners < 0:
        parser.error("--total and --parallel must be positive; --burners cannot be negative")
    if args.timeout is not None and args.timeout <= 0:
        parser.error("--timeout must be positive")
    if not args.test_file.is_file():
        parser.error(f"test file does not exist: {args.test_file}")
    if args.source_root is not None and not args.source_root.is_dir():
        parser.error(f"source root does not exist: {args.source_root}")
    if args.pythonpath_root is not None and not args.pythonpath_root.is_dir():
        parser.error(f"pythonpath root does not exist: {args.pythonpath_root}")
    if args.out_dir.exists():
        if not args.out_dir.is_dir() or any(args.out_dir.iterdir()):
            parser.error(f"output directory is not empty: {args.out_dir}")
    return args


def flake_traceback_location(stderr, test_file):
    location = None
    for line in stderr.splitlines():
        frame = FLAKE_TRACEBACK_FRAME.match(line)
        if frame and Path(frame.group("file")).resolve() == test_file.resolve():
            location = f'{test_file}:{frame.group("line")}'
    return location


def flake_source_revision(source_root):
    try:
        return subprocess.run(
            ["git", "-C", str(source_root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def flake_interpreter_version(interpreter):
    version = subprocess.run(
        [interpreter, "--version"], check=True, capture_output=True, text=True,
    )
    return version.stdout.strip() or version.stderr.strip()


def flake_stop_process(process, *, process_group=False):
    if process_group:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif process.poll() is None:
        process.kill()
    process.wait()


def flake_child_environment(pythonpath_root):
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(pythonpath_root), env.get("PYTHONPATH")))
    )
    return env


def flake_import_location(interpreter, source_root, env):
    probe = subprocess.run(
        [interpreter, "-c", FLAKE_IMPORT_PROBE], cwd=source_root, env=env,
        capture_output=True, text=True, check=False,
    )
    if probe.returncode:
        raise ValueError(f"spendguard import probe failed: {probe.stderr.strip()}")
    return Path(probe.stdout.strip()).resolve()


def flake_sigterm_interrupt(_signum, _frame):
    raise KeyboardInterrupt


def flake_measure_one(index, args, test_file, work_dir, child_env, active_children, active_lock, stop_requested, descriptor_budget=None):
    if descriptor_budget is None:
        capacity = flake_require_descriptor_capacity()
        descriptor_budget = FlakeDescriptorBudget(
            capacity if capacity is not None else
            FLAKE_LAUNCH_DESCRIPTORS + FLAKE_CLEANUP_DESCRIPTORS + FLAKE_COPY_DESCRIPTORS)
    run_dir = Path(tempfile.mkdtemp(prefix=f"run-{index}-", dir=work_dir))
    process = None
    try:
        temp_home = run_dir / "tmp"
        temp_home.mkdir()
        stdout_path = run_dir / "stdout"
        stderr_path = run_dir / "stderr"
        env = _child_env(str(run_dir), str(temp_home), MIN_RUNNER_SCALE, parent_env=child_env)
        env[FLAKE_RUN_INDEX_ENV] = str(index)
        timed_out = False
        with active_lock, descriptor_budget.reserve(FLAKE_LAUNCH_DESCRIPTORS):
            with stdout_path.open("wb") as stdout_file, stderr_path.open("wb") as stderr_file:
                if stop_requested.is_set():
                    raise RuntimeError("measurement stopped")
                process = subprocess.Popen(
                    [args.python, str(test_file)], cwd=args.source_root or Path.cwd(),
                    env=env, stdout=stdout_file, stderr=stderr_file, start_new_session=True,
                )
                started = time.monotonic()
                active_children.add(process)
        try:
            process.wait(timeout=args.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            flake_stop_process(process, process_group=True)
        wall_seconds = time.monotonic() - started
        with descriptor_budget.reserve(FLAKE_READ_DESCRIPTORS):
            stdout = stdout_path.read_text(errors="replace")
        failure = runner_script_failed(process.returncode, stdout) or timed_out
        row = {"run_index": index, "exit_code": process.returncode, "failed": failure,
               "wall_seconds": wall_seconds, "timed_out": timed_out,
               "spendguard_home": env["SPENDGUARD_HOME"], "tmpdir": str(temp_home),
               "failure_location": None, "stdout": None, "stderr": None}
        if failure:
            with descriptor_budget.reserve(FLAKE_READ_DESCRIPTORS):
                stderr = stderr_path.read_text(errors="replace")
            row["failure_location"] = flake_traceback_location(stderr + "\n" + stdout, test_file)
            failures_dir = args.out_dir / "failures"
            failures_dir.mkdir(exist_ok=True)
            for stream, path in (("stdout", stdout_path), ("stderr", stderr_path)):
                saved = failures_dir / f"run-{index}.{stream}"
                with descriptor_budget.reserve(FLAKE_COPY_DESCRIPTORS):
                    shutil.copyfile(path, saved)
                row[stream] = str(saved)
        return row
    finally:
        if process is not None:
            flake_stop_process(process, process_group=True)
            with active_lock:
                active_children.discard(process)
        if not args.keep_work:
            with descriptor_budget.reserve(FLAKE_CLEANUP_DESCRIPTORS):
                flake_remove_run_tree(run_dir)


def flake_fisher_two_sided(a_failed, a_total, b_failed, b_total):
    failures = a_failed + b_failed
    population = a_total + b_total
    denominator = math.comb(population, a_total)

    def probability(a_count):
        return math.comb(failures, a_count) * math.comb(population - failures, a_total - a_count) / denominator

    observed = probability(a_failed)
    lower = max(0, a_total - (population - failures))
    upper = min(a_total, failures)
    return min(1.0, sum(probability(value) for value in range(lower, upper + 1)
                        if probability(value) <= observed + sys.float_info.epsilon))


def flake_compare_summaries(paths):
    summaries = [json.loads(path.read_text()) for path in paths]
    for summary in summaries:
        if summary["total"] <= 0 or summary["failed"] < 0 or summary["failed"] > summary["total"]:
            raise ValueError("invalid summary counts")
    first, second = summaries
    result = {"a_rate": first["failed"] / first["total"],
              "b_rate": second["failed"] / second["total"],
              "fisher_two_sided_p": flake_fisher_two_sided(
                  first["failed"], first["total"], second["failed"], second["total"])}
    print(json.dumps(result, sort_keys=True))


def flake_measure_under_load(args):
    capacity = flake_require_descriptor_capacity()
    descriptor_budget = FlakeDescriptorBudget(capacity if capacity is not None else
        args.parallel * max(FLAKE_LAUNCH_DESCRIPTORS, FLAKE_CLEANUP_DESCRIPTORS) + FLAKE_RESULTS_DESCRIPTORS)
    test_file = args.test_file.resolve()
    args.out_dir = args.out_dir.resolve()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    work_dir = args.out_dir / "work"
    try:
        work_dir.mkdir(exist_ok=True)
        source_root = (args.source_root or Path.cwd()).resolve()
        pythonpath_root = (args.pythonpath_root or
                           (source_root / "src" if (source_root / "src").is_dir() else source_root)).resolve()
        child_env = flake_child_environment(pythonpath_root)
        imported_package = flake_import_location(args.python, source_root, child_env)
        import_matches_source = imported_package.is_relative_to(source_root)
    except BaseException:
        if not args.keep_work and work_dir.exists():
            flake_remove_run_tree(work_dir)
        raise
    started_at = datetime.now(timezone.utc).isoformat()
    active_children = set()
    active_lock = threading.Lock()
    stop_requested = threading.Event()
    burners = []
    rows = []
    pool = None
    previous_sigterm_handler = signal.signal(signal.SIGTERM, flake_sigterm_interrupt)
    try:
        for _ in range(args.burners):
            burners.append(subprocess.Popen([args.python, "-c", FLAKE_BURNER_PROGRAM],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        (args.out_dir / "burner_pids.json").write_text(json.dumps([burner.pid for burner in burners]))
        pool = ThreadPoolExecutor(max_workers=args.parallel)
        futures = [pool.submit(flake_measure_one, index, args, test_file, work_dir, child_env,
                               active_children, active_lock, stop_requested, descriptor_budget) for index in range(args.total)]
        with descriptor_budget.reserve(FLAKE_RESULTS_DESCRIPTORS), (args.out_dir / "runs.jsonl").open("w") as results_file:
            for future in as_completed(futures):
                row = future.result()
                rows.append(row)
                results_file.write(json.dumps(row) + "\n")
                results_file.flush()
                print(json.dumps({"obs": "progress", "unit": "runs", "current": len(rows),
                                  "expected": args.total}), flush=True)
    finally:
        with active_lock:
            stop_requested.set()
            for process in tuple(active_children):
                flake_stop_process(process, process_group=True)
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
        for burner in burners:
            flake_stop_process(burner)
        if not args.keep_work:
            flake_remove_run_tree(work_dir)
        signal.signal(signal.SIGTERM, previous_sigterm_handler)
    failed = sum(row["failed"] for row in rows)
    timed_out = sum(row["timed_out"] for row in rows)
    grouped = Counter(row["failure_location"] or "unknown" for row in rows
                      if row["failed"])
    summary = {"total": len(rows), "passed": len(rows) - failed, "failed": failed,
               "timed_out": timed_out, "failure_rate": failed / len(rows),
               "failures_by_location": dict(grouped),
               "parameters": {"test_file": str(test_file), "total": args.total,
                              "parallel": args.parallel, "burners": args.burners,
                              "out_dir": str(args.out_dir), "source_root": str(source_root),
                              "pythonpath_root": str(pythonpath_root),
                              "python": args.python, "timeout": args.timeout,
                              "keep_work": args.keep_work},
               "interpreter": os.path.abspath(shutil.which(args.python) or args.python),
               "interpreter_resolved": str(Path(shutil.which(args.python) or args.python).resolve()),
               "interpreter_version": flake_interpreter_version(args.python),
               "source_revision": flake_source_revision(source_root),
               "imported_spendguard": str(imported_package),
               "import_matches_source": import_matches_source,
               "host_cpu_count": os.cpu_count(), "burner_pids": [burner.pid for burner in burners],
               "started_at": started_at,
               "ended_at": datetime.now(timezone.utc).isoformat()}
    (args.out_dir / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    print(f"{summary['passed']}/{summary['total']} passed; {failed} failed "
          f"({summary['failure_rate']:.2%}); {timed_out} timed out; output: {args.out_dir}")
    if not import_matches_source:
        print(f"WARNING: imported spendguard from {imported_package}, outside source root {source_root}")


def flake_rate_cli(argv=None):
    args = flake_measurement_arguments(argv)
    try:
        if args.compare:
            flake_compare_summaries(args.compare)
        else:
            flake_measure_under_load(args)
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"harness error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(flake_rate_cli())
