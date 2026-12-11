"""Run ordered lane observations in isolated interpreter processes."""
import contextlib
import itertools
import json
import os
import subprocess
import sys
import tempfile


LANE_FAILURE_PROCESS_BATCH_SIZE = 64


def close_lane_failure_worker(process):
    if process.poll() is None:
        process.kill()
    process.wait()
    process.stdin.close()
    process.stdout.close()


def lane_failure_worker_main():
    from lane_failure_categorical_model import (
        LANE_FAILURE_DIMENSIONS, cache_lane_failure_fixture_model_facts, lane_failure_configured_defaults,
    )
    from lane_failure_branch_trace import observe_lane_failure_traced

    protocol = sys.stdout
    with contextlib.redirect_stdout(sys.stderr), cache_lane_failure_fixture_model_facts():
        observe_lane_failure_traced({key: values[0] for key, values in LANE_FAILURE_DIMENSIONS.items()})
        print(json.dumps({"defaults": lane_failure_configured_defaults()}), file=protocol, flush=True)
        for line in sys.stdin:
            cells = json.loads(line)
            results = [observe_lane_failure_traced(cell) for cell in cells]
            print(json.dumps(results), file=protocol, flush=True)


def observe_lane_failure_product(cells, defaults, workers):
    """Yield every result in input order; memory is bounded by workers and batch size."""
    if workers < 1:
        raise ValueError("workers must be positive")
    if workers == 1:
        from lane_failure_branch_trace import observe_lane_failure_traced
        from lane_failure_categorical_model import LANE_FAILURE_DIMENSIONS
        observe_lane_failure_traced({key: values[0] for key, values in LANE_FAILURE_DIMENSIONS.items()})
        for cell in cells:
            yield cell, observe_lane_failure_traced(cell)
        return
    with contextlib.ExitStack() as stack:
        processes = []
        for _ in range(workers):
            home = stack.enter_context(tempfile.TemporaryDirectory(prefix="spendguard-agent-lane-worker-"))
            env = {**os.environ, "SPENDGUARD_HOME": home}
            process = subprocess.Popen([sys.executable, __file__], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       text=True, env=env)
            processes.append(process)
            stack.callback(close_lane_failure_worker, process)
            ready = json.loads(process.stdout.readline())
            if ready["defaults"] != defaults:
                raise AssertionError(f"Worker configured defaults differ: expected {defaults}, observed {ready['defaults']}")
        source = iter(cells)
        while True:
            batches = [list(itertools.islice(source, LANE_FAILURE_PROCESS_BATCH_SIZE)) for _ in processes]
            if not any(batches):
                break
            for process, batch in zip(processes, batches, strict=True):
                if batch:
                    process.stdin.write(json.dumps(batch) + "\n")
                    process.stdin.flush()
            for process, batch in zip(processes, batches, strict=True):
                if batch:
                    line = process.stdout.readline()
                    if not line:
                        raise RuntimeError(f"Lane observation worker exited with code {process.poll()}")
                    results = json.loads(line)
                    if len(results) != len(batch):
                        raise AssertionError("Lane observation worker returned an incomplete batch")
                    yield from zip(batch, results, strict=True)
        for process in processes:
            process.stdin.close()
            code = process.wait()
            if code:
                raise RuntimeError(f"Lane observation worker exited with code {code}")


if __name__ == "__main__":
    lane_failure_worker_main()
