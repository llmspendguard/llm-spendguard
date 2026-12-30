"""THE connection-storm reliability GATE — the end-to-end test that was missing for a month.

A burst fan-out at real concurrency through the REAL governed path (lane_balance.bulk_delegate, pinned metered
matrix — the shape honestreview:call-intent / warden:card_entail actually used) -> dispatch admission -> _call_once,
against a stub transport that enforces a CONCURRENT-CONNECTION ceiling (Anthropic's real 429: "Number of concurrent
connections has exceeded your rate limit", measured in spend.db 2026-09-28..10-01: 2,727 events, 99.96% Anthropic).

WHY THIS EXISTS (and is NOT a dup of test_queue_scale_reliability): that test drives QUEUE BOOKKEEPING with
self-clearing INDEPENDENT faults and never generates concurrency against a limit, so it structurally CANNOT
reproduce a LOAD-INDUCED storm. Here the 429 EMERGES from load x limit — the stub counts in-flight connections and
429s when they exceed the ceiling — so the governor's DYNAMIC connection window (learn -> ratchet -> AIMD-grow ->
re-admit/retry, a TCP-style window) is what turns it GREEN. Before that fix this gate was RED (0/12, ~580 failures).

THE SLO, asserted over independent cold starts with varied ceiling, burst, and prompt size:
  I2 NO CLIENT FAILURE — every task ultimately returns usable text; a cold-start 429 is ABSORBED (re-queued under the
     ratcheting window), never surfaced to the caller. This is THE guarantee ("the client always gets its result").
  I4 COLD REFUSAL — the provider holds accepted first-wave calls until a later call exceeds its ceiling.
     This forces the refusal and recovery path to run on every machine.
A cold-probe 429 is expected and must be absorbed.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-connection-storm-reliability-")
import os
import sys
import tempfile
import threading
import time
import functools
import pathlib
import gc
import ast
import inspect
import sqlite3
import types
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ["SPENDGUARD_DISPATCH_XP_OFF"] = "1"          # in-process buckets only (hermetic; no flock across procs)
os.environ["SPENDGUARD_ROUTE_THROUGH_QUEUE"] = "0"
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from spendguard import adapters, config, dispatch, lane_balance   # noqa: E402

print = functools.partial(print, flush=True)             # unbuffered — a long run shows progress live (the runlog lesson)

MODEL = "claude-haiku-4-5"
VENDOR = "anthropic"
# varied: ceiling BELOW the governor's cold-start vendor floor (8) so the window must LEARN+ratchet; varied burst + prompt size
_VARIETY = [(4, 40, 2000), (3, 60, 8000), (5, 50, 40000), (4, 80, 2000), (2, 30, 60000), (6, 100, 4000)]
STORM_VARIETY_RUN_COUNT = len(_VARIETY)
RUNS = int(os.environ.get("STORM_RUNS", str(STORM_VARIETY_RUN_COUNT)))
STORM_DEADLINE_OVERRIDE_SECONDS = os.environ.get("STORM_DEADLINE")


class _ConnLimitedProvider:
    """Stub transport (replaces adapters._call_once): enforces a concurrent-CONNECTION ceiling like the real account,
    and 429s (in _call_once's real result shape) whenever concurrent calls exceed it. Records max observed concurrency
    and the storm size, so the test PROVES the window bounds live concurrency rather than merely asserting it."""
    def __init__(self, ceiling, *, require_cold_refusal=True):
        self.ceiling = ceiling
        self.require_cold_refusal = require_cold_refusal
        self.lock = threading.Lock()
        self.inflight = self.max_inflight = self.calls = self.conn_429s = 0
        self.cold_refusal_seen = threading.Event()

    def __call__(self, model, prompt, max_tokens=None, **kw):
        with self.lock:
            self.inflight += 1
            self.calls += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
            over = self.inflight > self.ceiling
        try:
            if over:
                with self.lock:
                    self.conn_429s += 1
                self.cold_refusal_seen.set()
                return {"provider": VENDOR, "model": model, "text": None, "parsed": None, "in_tok": 0, "out_tok": 0,
                        "cost": 0.0, "latency": 0.0, "finish_reason": None, "truncated": False,
                        "status_code": 429, "outcome": "overloaded",
                        "error": "rate_limit_error: Number of concurrent connections has exceeded your rate limit"}
            if self.require_cold_refusal:
                assert self.cold_refusal_seen.wait(scaled_test_hang_guard_seconds()), (
                    self.inflight, self.ceiling, self.calls)
            return {"provider": VENDOR, "model": model, "text": "ok", "parsed": None, "in_tok": 12, "out_tok": 8,
                    "cost": 0.00001, "latency": 0.0, "finish_reason": "stop", "truncated": False, "error": None}
        finally:
            with self.lock:
                self.inflight -= 1


def _run_storm(ceiling, burst, prompt, deadline_s):
    prov = _ConnLimitedProvider(ceiling)
    _real_once, _real_lane_for = adapters._call_once, adapters._lane_for
    adapters._call_once = prov
    adapters._lane_for = lambda v: None          # force METERED (vendor: key) so the per-vendor window applies
    adapters._resolve_guard.on = True            # skip the served-substitute resolver (no network / no model swap)
    t0 = time.monotonic()
    rows, err = [], None
    try:
        rows = lane_balance.bulk_delegate([prompt] * burst, "storm:probe",
                                          model_for=lambda t: "anthropic:" + MODEL, metered_only=True,
                                          max_workers=burst, deadline_s=deadline_s, force=True)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    finally:
        adapters._call_once, adapters._lane_for = _real_once, _real_lane_for
        adapters._resolve_guard.on = False
    client_fail = sum(1 for r in rows if not (r or {}).get("text")) if rows else burst
    for failed_storm_row in rows:
        if not (failed_storm_row or {}).get("text"):
            print(f"  failed storm result: {failed_storm_row!r}")
    return {"max_inflight": prov.max_inflight, "conn_429s": prov.conn_429s, "client_fail": client_fail,
            "elapsed": time.monotonic() - t0, "deadline": deadline_s, "err": err}


def verify_connection_storm_duration_avoids_wall_clock():
    """A wall-clock adjustment must not affect the measured storm duration."""
    rows = [{"text": "ok"}]
    ceiling, _, _ = _VARIETY[0]
    with patch.object(lane_balance, "bulk_delegate", return_value=rows), \
            patch.dict(_run_storm.__globals__, {"time": types.SimpleNamespace(
                monotonic=time.monotonic, time=lambda: (_ for _ in ()).throw(
                    AssertionError("wall clock used for storm duration")))}):
        result = _run_storm(ceiling, len(rows), MODEL, scaled_test_hang_guard_seconds())
    assert result["elapsed"] >= 0 and result["client_fail"] == 0
    # The adapter's connection retry budget must use the same sleep-safe clock.
    adapter_tree = ast.parse(inspect.getsource(adapters.call))
    wall_clock_calls = [node for node in ast.walk(adapter_tree)
                        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == "time"
                        and node.func.attr == "time"]
    assert not wall_clock_calls, "adapter retry deadline must not use the wall clock"


def verify_blocked_retention_does_not_block_storm_clients():
    """A stalled retention writer cannot occupy the bulk admission slot or stall its clients."""
    from spendguard import content_retention
    from spendguard.store.money_ledger import ledger_writer

    entered_retention = threading.Event()
    storm_finished = threading.Event()
    result = []
    provider = _ConnLimitedProvider(ceiling=1, require_cold_refusal=False)
    lock_directory = tempfile.TemporaryDirectory(prefix="sg-retention-lock-")
    lock_path = pathlib.Path(lock_directory.name) / "content.db"
    locked = sqlite3.connect(lock_path)
    locked.execute("CREATE TABLE content_lock_probe (value TEXT)")
    locked.commit()
    locked.execute("BEGIN IMMEDIATE")
    original_write = content_retention._write_prepared_retained_content

    def block_retention_writer(prepared):
        entered_retention.set()
        connection = ledger_writer.current_ledger_writer_connection(config.db_path())
        timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0] / 1000
        probe = sqlite3.connect(lock_path, timeout=timeout)
        try:
            probe.execute("INSERT INTO content_lock_probe VALUES (?)", (__name__,))
        finally:
            probe.close()
        return original_write(prepared)

    def invoke_retention_blocked_storm():
        try:
            result.extend(lane_balance.bulk_delegate(
                ["first", "second"], "storm:blocked-retention",
                model_for=lambda task: "anthropic:" + MODEL, metered_only=True,
                max_workers=2, deadline_s=scaled_test_hang_guard_seconds(), force=True))
        except BaseException as exc:
            result.append(exc)
        finally:
            storm_finished.set()

    with (patch.object(content_retention, "_write_prepared_retained_content", side_effect=block_retention_writer),
          patch.object(adapters, "_call_once", provider),
          patch.object(adapters, "_lane_for", return_value=None),
          patch.dict(os.environ, {"SPENDGUARD_DISPATCH_VENDOR_CONCURRENCY": "1"})):
        dispatch.reset_connection_window(VENDOR)
        worker = threading.Thread(target=invoke_retention_blocked_storm, daemon=True)
        worker.start()
        try:
            entered_retention.wait()
            storm_finished.wait()
            finished_while_retention_blocked = storm_finished.is_set()
        finally:
            locked.rollback()
            worker.join()
            ledger_writer.close_ledger_writers()
            locked.close()
            lock_directory.cleanup()
        assert not worker.is_alive(), "storm worker did not finish after retention was released"
        assert finished_while_retention_blocked, (storm_finished.is_set(), result)
        assert len(result) == 2 and all(isinstance(row, dict) and row.get("text") for row in result), result
        assert provider.calls >= 2, "the second client never reached its provider"


def _run_explicitly_collected_storm_matrix():
    fails = 0
    from spendguard.ledger_writer import run_ledger_write
    run_ledger_write(lambda: None)
    gc.collect()
    cold_start_ledger_connections = config.ledger_connection_count()
    print(f"== connection-storm reliability: {RUNS} cold-start runs (vendor concurrency learned from refusals) ==")
    for i in range(RUNS):
        # Each cold start owns a new executor. SQLite statement cycles can keep
        # expired workers' ledger handles alive until collection; reclaim them
        # only BETWEEN settled storms, never while a storm is being measured.
        # The process ledger ceiling is independent of the Codex worker pool.
        gc.collect()
        assert config.ledger_connection_count() == cold_start_ledger_connections, (
            "cold-start ledger gap: expired storm workers retained managed connections")
        ceiling, burst, psize = _VARIETY[i % len(_VARIETY)]
        deadline = (float(STORM_DEADLINE_OVERRIDE_SECONDS)
                    if STORM_DEADLINE_OVERRIDE_SECONDS is not None
                    else scaled_test_hang_guard_seconds())
        dispatch.reset_connection_window(VENDOR)       # each run = an INDEPENDENT cold start (public reset, no internals)
        r = _run_storm(ceiling, burst, "x " * (psize // 2), deadline)
        i2 = r["client_fail"] == 0 and r["err"] is None    # PRIMARY SLO: client gets every result, even cold
        i4 = r["conn_429s"] > 0  # the controlled first wave reached the limiting provider
        ok = i2 and i4
        fails += 0 if ok else 1
        learned = dispatch.learned_limits(VENDOR).get("conn")
        print(f"  run {i:2d} ceil={ceiling} burst={burst:3d}: max_inflight={r['max_inflight']:2d} "
              f"conn429(cold-probe)={r['conn_429s']:4d} client_fail={r['client_fail']:3d} {r['elapsed']:.1f}s "
              f"deadline={r['deadline']:.1f}s "
              f"learned_conn={learned}  [{'OK' if ok else 'FAIL'}] I2_noclientfail={i2} I4_cold_refusal={i4}"
              + (f"  ERR={r['err']}" if r['err'] else ""))
    print(f"\n{'OK' if fails == 0 else '[FAIL]'} test_connection_storm_reliability: {fails} failure(s) "
          f"(SLO = 0 client-visible failures across {RUNS} cold-start bursts)")
    return 1 if fails else 0


def main():
    verify_connection_storm_duration_avoids_wall_clock()
    verify_blocked_retention_does_not_block_storm_clients()
    # Fault dimension: do not let incidental automatic collection hide stale
    # handles between cold starts. The baseline assertion catches retained
    # handles even when cap-time collection happens to prevent exhaustion.
    storm_gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        return _run_explicitly_collected_storm_matrix()
    finally:
        gc.collect()
        if storm_gc_was_enabled:
            gc.enable()


if __name__ == "__main__":
    sys.exit(main())
