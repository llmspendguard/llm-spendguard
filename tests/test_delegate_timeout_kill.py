"""(b) The delegate hard-timeout-kill: a hung codex turn must FAIL FAST, not stall the next delegation.

Two gaps this guards against, both found by grounding the warm-daemon path (codex_daemon.run_warm):
  1. run_warm hardcoded CALL_TIMEOUT_S and IGNORED the caller's timeout — so a long agentic delegation got the short
     meta deadline and a `--timeout` was silently dropped. Now the caller's timeout wins; CALL_TIMEOUT_S is only the
     fallback when none is given.
  2. A caller deadline alone does not establish that the transport is wedged; lease activity and transport
     health determine retirement. The pool's separate chaos guard exercises the no-progress case.
  3. _route_agentic wires recycle_on_timeout=True and a generous config'd default timeout for an agentic codex route,
     while an explicit caller timeout still wins.

Offline: the real timeout path runs (the waiter event is never set), with ensure_running/_write_rpc stubbed so no
codex process is spawned. Zero spend, no network."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-delegate-timeout-kill-")
import os
import sys
import tempfile
import time
from types import SimpleNamespace

os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
os.environ["SPENDGUARD_NO_AUTOINSTALL"] = "1"
os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-tmo-")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard import codex_daemon, config_schema, delegate_router, delegate_worktrees  # noqa: E402

fails = []
DELEGATE_KILL_CALLER_TIMEOUT_SECONDS = 0.05
DELEGATE_KILL_PROMPTNESS_MULTIPLE = 300
DELEGATE_KILL_PROMPTNESS_SECONDS = DELEGATE_KILL_CALLER_TIMEOUT_SECONDS * DELEGATE_KILL_PROMPTNESS_MULTIPLE
def ck(label, cond):
    print(f"  [{'OK' if cond else 'FAIL'}] {label}")
    if not cond:
        fails.append(label)


def _fresh_daemon():
    """A real _CodexDaemon with spawn + stdin WRITE stubbed out — so run_warm exercises the genuine timeout path
    (its waiter event is never set) without ever touching a codex process."""
    d = codex_daemon._CodexDaemon()
    d.ensure_running = lambda: object()        # a truthy 'proc'; the real waiter/timeout machinery still runs
    d._write_rpc = lambda p, obj, **kwargs: None  # the RPC write is a no-op (no real stdin)
    d._cancel_idle_shutdown = lambda: None      # keep the idle timers inert in-test
    d._schedule_idle_shutdown = lambda: None
    return d


# ── 1. a caller timeout is HONORED on the warm path (not the fixed CALL_TIMEOUT_S) ──
d = _fresh_daemon()
d.shutdown = lambda: None                        # not under test here
t0 = time.monotonic()
r = d.run_warm("hi", timeout=DELEGATE_KILL_CALLER_TIMEOUT_SECONDS)
elapsed = time.monotonic() - t0
ck("the caller's deadline expires during admission", r.get("reason") == "dispatch_saturated"
   and r.get("error") == "codex admission deadline expired")
ck("a tiny caller timeout returns promptly", elapsed < DELEGATE_KILL_PROMPTNESS_SECONDS)

# ── 2. timeout=None falls back to CALL_TIMEOUT_S for admission (the documented default) ──
# (use a monkeypatched tiny CALL_TIMEOUT_S so the test is fast but still proves the FALLBACK branch)
_orig_call_timeout = codex_daemon.CALL_TIMEOUT_S
codex_daemon.CALL_TIMEOUT_S = 0.05
try:
    d2 = _fresh_daemon()
    d2.shutdown = lambda: None
    r2 = d2.run_warm("hi", timeout=None)
    ck("timeout=None uses CALL_TIMEOUT_S as the fallback admission deadline",
       r2.get("reason") == "dispatch_saturated" and r2.get("error") == "codex admission deadline expired")
finally:
    codex_daemon.CALL_TIMEOUT_S = _orig_call_timeout

# ── 3. A caller deadline alone does not retire the daemon ──
d3 = _fresh_daemon()
killed = []
d3.shutdown = lambda: killed.append(1)
d3.run_warm("hi", timeout=0.05, recycle_on_timeout=True)
ck("recycle_on_timeout=True preserves a daemon on caller deadline alone", killed == [])

d4 = _fresh_daemon()
not_killed = []
d4.shutdown = lambda: not_killed.append(1)
d4.run_warm("hi", timeout=0.05, recycle_on_timeout=False)
ck("the default (recycle_on_timeout=False) does NOT shut the daemon down (meta-fan keeps the server)", not_killed == [])

# ── 4. _route_agentic wires recycle_on_timeout=True + a generous default timeout for a codex agentic route ──
captured = {}
def _fake_run_prompt(prompt, **kwargs):
    captured.clear()
    captured.update(kwargs)
    return {"text": "ok", "in_tok": 1, "out_tok": 1, "error": None}

import spendguard.codex_exec as _cx        # noqa: E402
_orig_rp = _cx.run_prompt
_orig_spec = delegate_router.lane_registry.lane_spec
_orig_timeout_isolation = delegate_worktrees.run_isolated_delegate
_orig_delegate_time = delegate_router.time
delegate_router.time = SimpleNamespace(monotonic=lambda: 0.0)
delegate_worktrees.run_isolated_delegate = lambda executor, cwd, **isolation_dependencies: executor(cwd)
delegate_router.lane_registry.lane_spec = lambda plan: {"exec": "codex_exec", "provider": "openai", "agentic": True}
_cx.run_prompt = _fake_run_prompt
try:
    delegate_router._route_agentic("codex", "do a thing", "gpt-5.6-sol", None, "/tmp/repo")
    ck("agentic codex route sets recycle_on_timeout=True", captured.get("recycle_on_timeout") is True)
    agentic_timeout_setting = next(setting for setting in config_schema.SETTINGS
                                   if setting["section"] == "delegate"
                                   and setting["key"] == "agentic_timeout_s")
    ck("agentic codex route uses the independently declared default deadline",
       captured.get("timeout") == float(agentic_timeout_setting["default"]))
    ck("the declared agentic deadline exceeds the short meta deadline",
       captured.get("timeout") > codex_daemon.CALL_TIMEOUT_S)

    delegate_router._route_agentic("codex", "do a thing", "gpt-5.6-sol", 600, "/tmp/repo")
    ck("an EXPLICIT caller timeout wins over the agentic default", captured.get("timeout") == 600)
finally:
    _cx.run_prompt = _orig_rp
    delegate_router.lane_registry.lane_spec = _orig_spec
    delegate_worktrees.run_isolated_delegate = _orig_timeout_isolation
    delegate_router.time = _orig_delegate_time

print(f"\n{'[FAIL]' if fails else 'OK'} test_delegate_timeout_kill: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
