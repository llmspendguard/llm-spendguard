"""Measure cross-process hook admission under a synchronized synthetic burst."""
import argparse
import multiprocessing
import os
import queue
import math
import statistics
import tempfile
import time


LATENCY_CONCURRENCY = 8
LATENCY_SAMPLES_PER_WORKER = 100
NANOSECONDS_PER_MILLISECOND = 1_000_000
WORKER_POLL_SECONDS = 1


def admission_probe_worker(home, pool, limit, wait, hold, start, results):
    os.environ['SPENDGUARD_HOME'] = home
    from spendguard import dispatch

    start.wait()
    handle = dispatch.try_admit(pool, limit=limit, wait_s=wait)
    results.put(bool(handle))
    if handle:
        time.sleep(hold)
        handle.release()


def admission_latency_worker(home, pool, workers, samples, telemetry, start, results):
    os.environ['SPENDGUARD_HOME'] = home
    from spendguard import dispatch

    if not telemetry:
        dispatch._admission_record = lambda *args, **kwargs: None
    # Exclude imports and initialization, but retain the ordinary admission path.
    handle = dispatch.try_admit(pool, limit=workers, wait_s=0)
    if handle:
        handle.release()
    start.wait()
    durations = []
    for _ in range(samples):
        before = time.perf_counter_ns()
        handle = dispatch.try_admit(pool, limit=workers, wait_s=0)
        if handle is None:
            raise RuntimeError('latency probe unexpectedly shed an admission')
        handle.release()
        durations.append((time.perf_counter_ns() - before) / NANOSECONDS_PER_MILLISECOND)
    results.put(durations)


def admission_latency_run(ctx, home, pool, workers, samples, telemetry):
    start = ctx.Barrier(workers)
    results = ctx.Queue()
    processes = [ctx.Process(target=admission_latency_worker,
                             args=(home, pool, workers, samples, telemetry, start, results))
                 for _ in range(workers)]
    for process in processes:
        process.start()
    # Drain while workers run so a large result cannot fill the queue's pipe.
    durations = []
    received = 0
    while received < len(processes):
        try:
            durations.extend(results.get(timeout=WORKER_POLL_SECONDS))
            received += 1
        except queue.Empty:
            failures = [process.exitcode for process in processes if process.exitcode]
            if failures:
                for process in processes:
                    if process.is_alive():
                        process.terminate()
                    process.join()
                raise RuntimeError(f'latency probe workers failed: {failures}')
    for process in processes:
        process.join()
    failures = [process.exitcode for process in processes if process.exitcode]
    if failures:
        raise RuntimeError(f'latency probe workers failed: {failures}')
    durations.sort()
    p90 = durations[math.ceil(len(durations) * 0.9) - 1]
    return statistics.median(durations), p90, max(durations)


def admission_latency_report(ctx, home, pool, samples):
    for workers in (1, LATENCY_CONCURRENCY):
        measured = {}
        for telemetry in (False, True):
            measured[telemetry] = admission_latency_run(ctx, home, pool, workers, samples, telemetry)
            p50, p90, maximum = measured[telemetry]
            print(f'workers={workers} telemetry={"on" if telemetry else "off"} '
                  f'n={workers * samples} p50_ms={p50:.3f} p90_ms={p90:.3f} max_ms={maximum:.3f}')
        print(f'workers={workers} added_p90_ms={measured[True][1] - measured[False][1]:.3f}')


def admission_probe_main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers', type=int)
    parser.add_argument('--hold', type=float)
    parser.add_argument('--limit', type=int, default=None)
    parser.add_argument('--wait', type=float, default=None)
    parser.add_argument('--pool', required=True)
    parser.add_argument('--latency', action='store_true', help='measure admit+release latency with telemetry on and off')
    parser.add_argument('--samples', type=int, default=LATENCY_SAMPLES_PER_WORKER)
    args = parser.parse_args()
    if args.samples <= 0:
        parser.error('samples must be positive')
    if not args.latency and (args.workers is None or args.hold is None):
        parser.error('--workers and --hold are required unless --latency is selected')
    if not args.latency and (args.workers <= 0 or args.hold < 0 or (args.limit is not None and args.limit <= 0)):
        parser.error('workers and limit must be positive; hold must be nonnegative')
    if args.wait is not None and args.wait < 0:
        parser.error('wait must be nonnegative')
    ctx = multiprocessing.get_context('spawn')
    with tempfile.TemporaryDirectory(prefix='spendguard-admission-probe-') as home:
        # The gate imports config at interpreter startup; children must inherit the
        # isolated home before they start, rather than setting it after import.
        os.environ['SPENDGUARD_HOME'] = home
        if args.latency:
            admission_latency_report(ctx, home, args.pool, args.samples)
            return
        start = ctx.Barrier(args.workers)
        results = ctx.Queue()
        workers = [ctx.Process(target=admission_probe_worker,
                               args=(home, args.pool, args.limit, args.wait, args.hold, start, results))
                   for _ in range(args.workers)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        failures = [worker.exitcode for worker in workers if worker.exitcode]
        if failures:
            raise RuntimeError(f'probe workers failed: {failures}')
        admitted = sum(results.get() for _ in workers)
        shed = args.workers - admitted
        print(f'admitted={admitted} shed={shed} shed_rate={shed / args.workers:.3f}')


if __name__ == '__main__':
    admission_probe_main()
