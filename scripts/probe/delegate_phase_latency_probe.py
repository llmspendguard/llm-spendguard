"""Measure durable Codex delegate timing; estimate and approve the run before invoking."""
import argparse
import json
import statistics
import time

import spendguard
spendguard.require()

from spendguard.manage.token_operations import delegate_jobs, delegate_router


def run_delegate_phase_latency_probe(task, count, cwd, timeout, intent):
    """Execute paired cold and warm jobs and print observed phase medians in milliseconds."""
    results = {}
    for warm in (False, True):
        samples = []
        for _ in range(count):
            started = time.monotonic()
            job = delegate_router.start_delegate_job(task, provider="codex", cwd=cwd, timeout=timeout,
                                                     intent=intent, detached=True, warm=warm)
            if job.get("state") != "running":
                raise RuntimeError(f"delegate did not start: {job}")
            result = delegate_jobs.wait_for_delegate_job(job["job_id"], timeout=timeout)
            if result.get("state") != "done":
                raise RuntimeError(f"delegate did not complete: {result}")
            status = delegate_jobs.read_delegate_job(job["job_id"])
            phases = status.get("phase_timings") or {}
            samples.append({"total_ms": (time.monotonic() - started) * 1000, "setup_ms": None, **phases})
        keys = ("total_ms", "spawn_ms", "handshake_ms", "completion_ms", "thread_start_ms", "turn_ms", "hook_duration_sum_ms",
                "command_duration_sum_ms", "mcp_startup_observed_ms", "first_token_ms", "model_ms")
        results["warm" if warm else "cold"] = {
            key: statistics.median(values) if values else {"status": "unobservable", "reason": next(
                (sample.get("unobservable_reasons", {}).get(key) for sample in samples
                 if sample.get("unobservable_reasons", {}).get(key)),
                "no timestamped phase evidence was recorded for this job") }
            for key in keys if (values := [sample[key] for sample in samples
                                          if isinstance(sample.get(key), (int, float))]) or True}
    print(json.dumps(results, indent=2, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, help="trivial self-contained agentic task")
    parser.add_argument("--count", required=True, type=int, help="number of jobs per mode")
    parser.add_argument("--cwd", required=True, help="trusted repository for delegated work")
    parser.add_argument("--timeout", required=True, type=float, help="per-job deadline in seconds")
    parser.add_argument("--intent", required=True, help="spend attribution intent")
    args = parser.parse_args()
    if args.count < 1 or args.timeout <= 0:
        parser.error("count and timeout must be positive")
    run_delegate_phase_latency_probe(args.task, args.count, args.cwd, args.timeout, args.intent)


if __name__ == "__main__":
    main()
