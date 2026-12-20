"""Every lane MISS row carries a STRUCTURED reason code (a closed vocabulary), not just a prose `error`.

The ask: "add the structured reason on lane error rows ... make sure these are valid." A caller degrading a lane
fan to Batch (refuse_billed=True → split served/unserved → batch the remainder) must route the UNSERVED set by
CAUSE — retry lanes (dispatch/quota), send to batch (empty/shape_miss/lane_error/arity_miss), or investigate
(call_raised/api_error) — WITHOUT string-sniffing the human `error`. This guard asserts, on the real bulk_delegate
row-builder (lane machinery + adapters.call stubbed; no network, no spend):
  • each miss path sets the RIGHT reason from the closed vocabulary,
  • a SERVED row (has text) has reason=None — a reason is a miss signal, never noise on a success,
  • NO error row (text is None) is ever reason-less,
• a queue-slot TIMEOUT (DispatchTimeout) is NOT a fan-halt: it becomes THIS task's 'admission_timeout' MISS row
    (contained, then batched/queued/retried), so one saturated task never aborts the fan or crashes the caller —
    only a genuine SPEND REFUSAL still halts (asserted in test_bulk_delegate_never_crashes.py).
Vision-specific reason codes (no_image/image_too_big/…) are asserted in test_bulk_vision_fan.py.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-error-reason-")
import os
import sqlite3
from unittest.mock import patch
import sys
import tempfile

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-lanereason-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from _script_checks import record_script_check
from spendguard import (adapters, lane_balance, lane_catalog, lane_bandit, lane_economics,
                        dispatch as _dispatch)
from spendguard.dispatch import DispatchTimeout

LANE_STORE_FAILURE_SQL = "SELECT * FROM absent_lane_store_table"
LANE_STORE_FAILURE_LIMITS = [(1.0, 1, None)]
LANE_STORE_FAILURE_TASK = "lane-store-failure"
LANE_STORE_FAILURE_INTENT = "lane-store-failure:probe"
LANE_STORE_FAILURE_EXPECTED_REASON = "dispatch"
LANE_STORE_FAILURE_RPM = 60
LANE_STORE_FAILURE_DEADLINE = 1.0
LANE_STORE_FAILURE_ERROR_PREFIX = "shared rate store"
LANE_STORE_REAL_ACQUIRE = _dispatch.acquire

fails = []




# ── one good arm, governor open, cooling off — the minimal harness so bulk_delegate runs exactly one task on a lane ──
lane_catalog.arms = lambda flt=None: [("codex", "gpt-5.6-luna")]
lane_catalog.lane_provider = lambda l: "openai"
lane_bandit._arm_cooling = lambda l, u: False
lane_bandit.arm_stats = lambda intent: {("codex", "gpt-5.6-luna"): {"winrate": 1.0, "trials": 2}}
lane_economics.prompt_lane_reserved = lambda lane: False
adapters._lane_cooling = lambda ln: False
_dispatch.release = lambda *a, **k: None

# The closed vocabulary a caller may switch on. A reason OUTSIDE this set is a silent contract break.
ALLOWED = {None, "dispatch", "dispatch_saturated", "admission_timeout", "call_raised", "empty", "shape_miss", "lane_error", "quota",
           "arity_miss", "arity_check_error", "api_error",
           "no_vision_model", "no_image", "image_too_big", "image_unreadable"}

_SERVED = {"text": "ok", "parsed": None, "cost": 0.0, "executor": "codex",
           "provider": "openai", "model": "gpt-5.6-luna", "error": None}


def _acquire_ok(*a, **k):
    return 0.0


def row_for(call_result_or_exc, *, acquire=_acquire_ok, expect_ids=None):
    """Run ONE task through the real bulk_delegate row-builder with adapters.call / dispatch.acquire stubbed."""
    _dispatch.acquire = acquire
    if isinstance(call_result_or_exc, BaseException):
        def _c(model, prompt, **kw):
            raise call_result_or_exc
    else:
        def _c(model, prompt, **kw):
            return dict(call_result_or_exc)
    adapters.call = _c
    rows = lane_balance.bulk_delegate(["task-0"], "lane-reason:probe", force=True, expect_ids=expect_ids)
    return rows[0]


# ── SERVED: a real answer → reason is None (a reason is a MISS signal, never noise on a success) ──
r = row_for(_SERVED)
record_script_check(fails, "SERVED row (has text) → reason is None", r.get("text") == "ok" and r.get("reason") is None)

# ── adapters MISS reasons propagate onto the row verbatim (refuse_billed path: text=None + reason + error) ──
for code in ("empty", "shape_miss", "lane_error", "quota"):
    r = row_for({"text": None, "cost": None, "executor": "codex", "provider": "openai",
                 "model": "gpt-5.6-luna", "reason": code, "error": f"refused: {code}"})
    record_script_check(fails, f"adapters miss reason '{code}' → row.reason == '{code}'", r.get("reason") == code and r.get("text") is None)

# ── api_error: refuse_billed=False and the METERED fallback failed → adapters gives an error but NO reason ──
r = row_for({"text": None, "cost": 0.0, "executor": "api", "provider": "openai",
             "model": "gpt-5.6-luna", "error": "HTTP 500 from provider"})
record_script_check(fails, "metered-fallback failure (error, no adapters reason) → row.reason == 'api_error'",
   r.get("reason") == "api_error" and r.get("text") is None)

# ── call_raised: adapters.call itself raises (it normally returns an error dict) ──
r = row_for(ValueError("adapters exploded"))
record_script_check(fails, "adapters.call raises → row.reason == 'call_raised'", r.get("reason") == "call_raised" and r.get("text") is None)

# ── dispatch: a NON-deliberate governor error becomes a 'dispatch' row (retryable, not a shape/quota miss) ──
def _acquire_boom(*a, **k):
    raise RuntimeError("governor backend down")


r = row_for(_SERVED, acquire=_acquire_boom)
record_script_check(fails, "non-deliberate governor error → row.reason == 'dispatch'", r.get("reason") == "dispatch" and r.get("text") is None)

# A real SQLite store failure must refuse before the stub transport is invoked.
def lane_store_failure_refuses_without_transport():
    from spendguard import xp_rate_window as rate
    with sqlite3.connect(":memory:") as connection:
        try:
            connection.execute(LANE_STORE_FAILURE_SQL)
        except sqlite3.Error as error:
            store_error = error
    calls = []
    governor_errors = []
    def capture_lane_governor_error(*args, **kwargs):
        try:
            return LANE_STORE_REAL_ACQUIRE(*args, **kwargs)
        except Exception as error:
            governor_errors.append(error)
            raise
    def count_lane_transport(*args, **kwargs):
        calls.append(True)
        return dict(_SERVED)
    governor = _dispatch.Governor()
    with patch.object(_dispatch, "acquire", capture_lane_governor_error), \
         patch.object(adapters, "call", count_lane_transport), \
         patch.object(adapters, "_lane_for", return_value=None), \
         patch.object(_dispatch, "_GOV", governor), \
         patch.object(_dispatch, "_off", return_value=False), \
         patch.object(rate, "_xp_rate_off", return_value=False), \
         patch.object(_dispatch, "_catalog_rate", return_value=(LANE_STORE_FAILURE_RPM, 0)), \
         patch.object(_dispatch, "_learned_conn", return_value=0), \
         patch.object(_dispatch._LearnedLimits, "for_vendor", return_value={}), \
         patch.object(rate, "_commit_rate_window_reservation", side_effect=store_error):
        row = lane_balance.bulk_delegate([LANE_STORE_FAILURE_TASK], LANE_STORE_FAILURE_INTENT,
                                         deadline_s=LANE_STORE_FAILURE_DEADLINE, force=True)[0]
    observed = f"observed {type(row).__name__}: {row}; transport calls={calls}"
    assert row.get("reason") == LANE_STORE_FAILURE_EXPECTED_REASON and row.get("text") is None and not calls, observed
    assert governor_errors, observed
    assert type(store_error).__name__ in row.get("error", ""), observed
    assert str(store_error) in row.get("error", ""), observed
    assert str(governor_errors[0]) in row.get("error", ""), observed
    print(f"lane store failure row error: {row.get('error')}")


def api_store_failure_row_keeps_full_store_error():
    from spendguard import xp_rate_window as rate
    with sqlite3.connect(":memory:") as connection:
        try:
            connection.execute(LANE_STORE_FAILURE_SQL)
        except sqlite3.Error as error:
            store_error = error
    calls = []
    governor_errors = []
    def capture_api_governor_error(*args, **kwargs):
        try:
            return LANE_STORE_REAL_ACQUIRE(*args, **kwargs)
        except Exception as error:
            governor_errors.append(error)
            raise
    def count_api_transport(*args, **kwargs):
        calls.append(True)
        return dict(_SERVED)
    governor = _dispatch.Governor()
    with patch.object(_dispatch, "acquire", capture_api_governor_error), \
         patch.object(adapters, "call", count_api_transport), \
         patch.object(adapters, "_lane_for", return_value=None), \
         patch.object(_dispatch, "_GOV", governor), \
         patch.object(_dispatch, "_off", return_value=False), \
         patch.object(rate, "_xp_rate_off", return_value=False), \
         patch.object(_dispatch, "_catalog_rate", return_value=(LANE_STORE_FAILURE_RPM, 0)), \
         patch.object(_dispatch, "_learned_conn", return_value=0), \
         patch.object(_dispatch._LearnedLimits, "for_vendor", return_value={}), \
         patch.object(rate, "_commit_rate_window_reservation", side_effect=store_error):
        row = lane_balance.bulk_delegate([LANE_STORE_FAILURE_TASK], LANE_STORE_FAILURE_INTENT,
                                         deadline_s=LANE_STORE_FAILURE_DEADLINE, force=True,
                                         model_for=lambda task: f"{_SERVED['provider']}:{_SERVED['model']}")[0]
    observed = f"observed {type(row).__name__}: {row}; transport calls={calls}"
    assert row.get("reason") == LANE_STORE_FAILURE_EXPECTED_REASON and row.get("text") is None and not calls, observed
    assert governor_errors, observed
    assert type(store_error).__name__ in row.get("error", ""), observed
    assert str(store_error) in row.get("error", ""), observed
    assert str(governor_errors[0]) in row.get("error", ""), observed
    print(f"api store failure row error: {row.get('error')}")


try:
    lane_store_failure_refuses_without_transport()
    record_script_check(fails, "rate store failure → dispatch refusal without transport", True)
except Exception as error:
    record_script_check(fails, f"rate store failure → dispatch refusal without transport: {type(error).__name__}: {error}", False)

try:
    api_store_failure_row_keeps_full_store_error()
    record_script_check(fails, "api rate store failure → dispatch refusal without transport", True)
except Exception as error:
    record_script_check(fails, f"api rate store failure → dispatch refusal without transport: {type(error).__name__}: {error}", False)

# ── arity_miss: a shape-perfect but INCOMPLETE envelope (dropped ids) → a MISS with reason 'arity_miss' ──
r = row_for({**_SERVED, "text": '{"results":[]}'}, expect_ids=lambda t: ["id1", "id2"])
record_script_check(fails, "incomplete envelope (ids dropped) → row.reason == 'arity_miss'",
   r.get("reason") == "arity_miss" and r.get("text") is None)

# ── arity_check_error: the completeness check ITSELF broke → fail CLOSED (a MISS, retried; never a swallowed pass) ──
def _boom_ids(task):
    raise RuntimeError("expect_ids blew up")


r = row_for({**_SERVED, "text": '{"results":[{"id":"id1"}]}'}, expect_ids=_boom_ids)
record_script_check(fails, "completeness check error → row.reason == 'arity_check_error' (fail closed)",
   r.get("reason") == "arity_check_error" and r.get("text") is None)

# ── QUEUE-SLOT TIMEOUT: a saturated slot (DispatchTimeout) is NOT a fan-halt — it becomes THIS task's
#    'admission_timeout' MISS row (contained → batched/queued/retried), so one saturated task can never abort the
#    fan or crash the caller. dispatch.acquire_or_none() converts the timeout; only a genuine SPEND REFUSAL still
#    halts (asserted in test_bulk_delegate_never_crashes.py).
def _acquire_saturated(*a, **k):
    raise DispatchTimeout("no slot within deadline")


r = row_for(_SERVED, acquire=_acquire_saturated)
record_script_check(fails, "a DispatchTimeout (queue-slot timeout) → an 'admission_timeout' MISS row, the fan is NOT halted",
   r.get("reason") == "admission_timeout" and r.get("text") is None)

# ── the whole vocabulary is closed: every reason produced above is a known code (no silent contract break) ──
_seen = set()
for res, eids in ((_SERVED, None),
                  ({"text": None, "reason": "empty", "error": "x"}, None),
                  ({"text": None, "error": "HTTP 500"}, None),
                  (ValueError("boom"), None),
                  ({**_SERVED, "text": '{"results":[]}'}, lambda t: ["id1"])):
    _seen.add(row_for(res, expect_ids=eids).get("reason"))
record_script_check(fails, "every reason emitted is in the closed ALLOWED vocabulary", _seen <= ALLOWED)

print(("[OK]" if not fails else "[FAIL]") + " lane error reason: %d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
