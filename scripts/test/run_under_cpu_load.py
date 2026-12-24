#!/usr/bin/env python3
"""Run a command under CPU contention and reap only this harness's workers."""

import argparse
import os
import subprocess
import sys
import time


CPU_WORKERS_PER_CORE = 2
CPU_WORKER_PROGRAM = "while True: pass"


def run_command_under_cpu_load(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=CPU_WORKERS_PER_CORE * (os.cpu_count() or 1))
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command and args.command[0] == "--" else args.command
    if args.workers < 0 or not command:
        parser.error("provide a command and a nonnegative worker count")

    workers = []
    try:
        for _ in range(args.workers):
            workers.append(subprocess.Popen(
                [sys.executable, "-c", CPU_WORKER_PROGRAM],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ))
        print(f"cpu load workers: {[worker.pid for worker in workers]}", flush=True)
        started = time.monotonic()
        result = subprocess.run(command, check=False)
        print(f"command exit={result.returncode} elapsed={time.monotonic() - started:.3f}s", flush=True)
        return result.returncode
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.terminate()
        for worker in workers:
            worker.wait()
        print(f"stopped cpu load workers: {[worker.pid for worker in workers]}", flush=True)


if __name__ == "__main__":
    sys.exit(run_command_under_cpu_load())
