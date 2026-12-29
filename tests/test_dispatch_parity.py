"""Guard — api ↔ MCP ↔ cli PARITY for the rate-admission / queue / reasoning-cut observability + config knobs.
ONE assembler (dispatch.admission_state) feeds BOTH the CLI (`spendguard dispatch`) and the MCP tool
(spendguard_dispatch_state), so the three surfaces cannot drift; the MCP spendguard_config tool exposes every
config_schema knob (incl. the new rate-admission / reasoning-economics ones) with its current value and NO secrets."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-dispatch-parity-")
import contextlib
import io
import json
import os
import sys
import tempfile

os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="spendguard-parity-"))

from spendguard import cli, config_schema, dispatch, lane_queue, mcp_server

_fails = []
def ck(label, cond):
    if not cond:
        _fails.append(label)
    print(f"  [{'OK' if cond else 'FAIL'}] {label}")

# ── (1) the assembler + its two renderers agree (the parity core) ──
print("-- (1) admission_state is the ONE source; MCP + CLI render the same keys --")
st = dispatch.admission_state()
ck("assembler has all admission sections", set(st) == {"admission", "manage_all", "governor", "learned_limits", "queue",
                                                   "deadline_cancels", "unhonored_efforts", "runaways",
                                                   "intent_cap_refusals", "ungated_fans", "concurrency_evidence"})
ck("queue depth includes PARKED (Step-4 backpressure is visible)", "parked" in (st.get("queue") or {}))

tool = mcp_server._TOOLS["spendguard_dispatch_state"][2]({})
ck("MCP spendguard_dispatch_state carries every assembler section", all(k in tool for k in st))

buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = cli._dispatch(["dispatch", "--json"])
cli_data = json.loads(buf.getvalue())
ck("CLI `dispatch --json` exits 0 and emits the SAME sections (api/MCP/cli parity)",
   rc == 0 and set(cli_data) == set(st))

# Exercise populated fields, not just the existence of the surrounding section.
_saved_admission_state = dispatch.admission_state
_admission_fixture = {"hooks": {"held": 1, "limit": 2, "holders": [{"pid": 123, "age_s": 4}],
                               "shed_count": 3, "shed_rate": 0.5, "caller_limited": True,
                               "derived_capacity": 6, "hold_p50_s": 1.0, "hold_p90_s": 2.0,
                               "window_s": 60, "bookkeeping_errors": 0}}
dispatch.admission_state = lambda: {**st, "admission": _admission_fixture}
try:
    tool_admission = mcp_server._TOOLS["spendguard_dispatch_state"][2]({})["admission"]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli._dispatch(["dispatch", "--json"])
    cli_admission = json.loads(buf.getvalue())["admission"]
    ck("populated admission fields have API/MCP/CLI parity",
       dispatch.admission_state()["admission"] == tool_admission == cli_admission == _admission_fixture)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli._dispatch(["dispatch"])
    ck("human CLI shows every populated admission field", all(key in buf.getvalue() for key in _admission_fixture["hooks"]))
finally:
    dispatch.admission_state = _saved_admission_state

_parity_pool = "dispatch-parity-admission"
_parity_limit = 1
_parity_no_wait = 0
_parity_handle = dispatch.try_admit(_parity_pool, limit=_parity_limit, wait_s=_parity_no_wait)
try:
    ck("parity probe saturates admission", dispatch.try_admit(_parity_pool, limit=_parity_limit,
                                                               wait_s=_parity_no_wait) is None)
    api_pool = dispatch.admission_state()["admission"][_parity_pool]
    mcp_pool = mcp_server._TOOLS["spendguard_dispatch_state"][2]({})["admission"][_parity_pool]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli._dispatch(["dispatch", "--json"])
    cli_pool = json.loads(buf.getvalue())["admission"][_parity_pool]
    fields = set(_admission_fixture["hooks"])
    ck("real saturated pool exposes every admission field on API/MCP/CLI",
       all(fields <= set(pool) for pool in (api_pool, mcp_pool, cli_pool)))
    ck("real shed counts agree across API/MCP/CLI",
       api_pool["shed_count"] == mcp_pool["shed_count"] == cli_pool["shed_count"] > 0)
finally:
    if _parity_handle is not None:
        _parity_handle.release()

_saved_queue_row_status = lane_queue.queue_row_status
lane_queue.queue_row_status = lambda row_id: {"id": row_id, "disposition": "retired", "reason": "stale_age"}
try:
    status_tool = mcp_server._TOOLS["spendguard_dispatch_state"][2]({"id": 41})
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        status_rc = cli._dispatch(["dispatch", "--id", "41"])
    status_cli = json.loads(buf.getvalue())
    ck("per-id queue status has MCP/CLI parity", status_rc == 0 and status_cli == status_tool)
finally:
    lane_queue.queue_row_status = _saved_queue_row_status

# ── (2) config parity: the MCP config tool exposes every NEW knob, with values, and NO secrets ──
print("-- (2) MCP spendguard_config exposes the new knobs (with current values) and never a secret --")
cfg = mcp_server._TOOLS["spendguard_config"][2]({})
keys = {k["key"] for k in cfg["knobs"]}
for knob in ("dispatch.manage_all", "dispatch.admit_wait_s", "dispatch.cooldown_cap_s", "advisor.queue_park_backoff_s",
             "advisor.queue_max_parks", "bulkgate.reasoning_out_estimate", "advisor.reasoning_deadline_floor_s",
             "bulkgate.runaway_factor"):
    ck(f"MCP config exposes {knob}", knob in keys)
ck("every listed knob carries a current value + a description", all("value" in k and k.get("desc") for k in cfg["knobs"]))
_secret_keys = {"%s.%s" % (s["section"], s["key"]) for s in config_schema.SETTINGS if s.get("secret")}
ck("no secret knob is exposed over MCP", not (_secret_keys & keys) and bool(_secret_keys))

# ── (3) both new tools are registered (discoverable via tools/list) ──
print("-- (3) the new capabilities are registered as MCP tools (discoverable) --")
ck("spendguard_dispatch_state + spendguard_config are registered",
   "spendguard_dispatch_state" in mcp_server._TOOLS and "spendguard_config" in mcp_server._TOOLS)

print(f"\n{'[FAIL]' if _fails else 'OK'} test_dispatch_parity: {len(_fails)} failure(s)")
sys.exit(1 if _fails else 0)
