"""GUARD — reliability.sweep probes metered providers CONCURRENTLY, not serially. The serial loop made N raw-key
probes take up to N*timeout_s and OVERRAN the spendguard_health(run=true) MCP call window (a peer session hit this
on b4ddcd3, which added the raw-key metered_only sweep); concurrent, the sweep is bounded by the SLOWEST single
probe, so N providers fit the same window one does. Pins: (a) every provider is still probed with the right
result shape, (b) every probe rendezvous overlaps. Hermetic: adapters.call is stubbed; no
network, no spend, no ledger."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reliability-concurrent-probes-")
import os
import sys
import tempfile
import concurrent.futures
import queue
from unittest.mock import patch
import threading

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-relconc-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from _script_checks import record_script_check
from spendguard import adapters, reliability, lanes   # noqa: E402

fails = []



N = 4
PROBE_SYNC_SECONDS = 90
probe_concurrent_start = threading.Barrier(N)
reliability.plan = lambda: {"estimate": {}, "lanes": [], "metered": [(f"prov{i}", "m") for i in range(N)]}
reliability.sweep_estimate = lambda pl=None: {}
lanes.probe = lambda timeout_s=None, deadline=None, scheduling=None: []


def _slow_call(model, prompt, **kw):
    probe_concurrent_start.wait(PROBE_SYNC_SECONDS)
    return {"error": None, "executor": "api", "served_by_metered_api": True, "cost": 0.0001, "truncated": False}


adapters.call = _slow_call

# The concurrency contract is separate from health deadline behavior. Wait on the
# setup and probe completions here so scheduler pauses cannot consume that deadline.
_original_queue_get = queue.Queue.get
_original_futures_wait = concurrent.futures.wait
with patch.object(queue.Queue, "get", lambda self, block=True, timeout=None: _original_queue_get(self, block=block)), \
        patch.object(concurrent.futures, "wait", lambda futures, timeout=None: _original_futures_wait(futures)):
    res = reliability.sweep(run=True, timeout_s=5)

record_script_check(fails, f"all {N} metered providers were probed", len(res["metered"]) == N)
record_script_check(fails, "each carries the raw-key result shape (reachable/executor/latency)",
   all(set(res["metered"][f"prov{i}"]) >= {"reachable", "executor", "latency", "reason"} for i in range(N)))
record_script_check(fails, "all api-served → reachable (raw key verified)", all(res["metered"][f"prov{i}"]["reachable"] for i in range(N)))
record_script_check(fails, "all probes rendezvoused concurrently", not probe_concurrent_start.broken)

print(f"\n{'[FAIL]' if fails else 'OK'} test_reliability_concurrent_probes: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
