"""Daily anomaly detection (anomaly.py) — the automated version of the gut that caught both 2× P0s.
Guards: a doubled TOTAL trips even when each source looks tame (the exact P0 shape); robust to a prior
legit spike (median/MAD, not mean/std); never flags penny days, short histories, or normal variation;
report.py is actually wired through it. Offline, zero spend."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-anomaly-")
import os, sys, tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-anomaly-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from _script_checks import record_script_check  # noqa: E402

from spendguard import anomaly

fails = []
def days(vals, today_val=None):
    m = {f"2026-06-{i+1:02d}": v for i, v in enumerate(vals)}
    if today_val is not None:
        m["2026-07-01"] = today_val
    return m

T = "2026-07-01"

# ── stable history + normal today → clean ──
record_script_check(fails, "stable series not flagged", anomaly.flag_today(days([20, 22, 19, 21, 20, 23, 21, 20], 22), T) is None)
# ── the P0 shape: today ≈ 2×+ history → flagged ──
f = anomaly.flag_today(days([20, 22, 19, 21, 20, 23, 21, 20], 95), T)
record_script_check(fails, "~5x spike flagged", f is not None and f["z"] >= anomaly.Z_THRESHOLD and f["usd"] == 95)
# ── robustness: ONE legit prior spike must not poison the baseline (mean/std would) ──
f = anomaly.flag_today(days([20, 22, 19, 400, 20, 23, 21, 20], 95), T)
record_script_check(fails, "prior spike doesn't mask today's anomaly (median/MAD)", f is not None)
# ── guards against noise ──
record_script_check(fails, "short history (<7d) not judged", anomaly.flag_today(days([20, 21, 22], 500), T) is None)
record_script_check(fails, "penny day never flagged", anomaly.flag_today(days([0.1] * 10, 0.9), T) is None)
record_script_check(fails, "flat-zero history + real spend today flagged", anomaly.flag_today(days([0.0] * 10, 25), T) is not None)
record_script_check(fails, "constant nonzero history, same today → clean", anomaly.flag_today(days([50.0] * 10, 50.0), T) is None)
record_script_check(fails, "modest excess (<1.5x median) → not flagged", anomaly.flag_today(days([100, 101, 99, 100, 102, 98, 100, 101], 130), T) is None)
record_script_check(fails, "~1.8x systematic inflation (the P0 shape) IS flagged", anomaly.flag_today(days([100, 101, 99, 100, 102, 98, 100, 101], 180), T) is not None)

# ── lines(): TOTAL catches a spike hiding in a source too NEW to judge on its own (short history) ──
oai = days([20, 22, 19, 21, 20, 23, 21, 20], 21)                       # established + calm
rt = {"2026-06-29": 5, "2026-06-30": 6, T: 60}                          # 3 days old → not judged alone
out = anomaly.lines({"OpenAI batch": oai, "Real-time": rt}, T)
total = {day: oai.get(day, 0) + rt.get(day, 0) for day in set(oai) | set(rt)}
total_flag = anomaly.flag_today(total, T)
expected_line = (f"  ANOMALY TOTAL: today ${total_flag['usd']:,.2f} is z={total_flag['z']:.1f} "
                 f"vs {total_flag['days']}d history (median ${total_flag['median']:,.2f}) "
                 "— verify against provider totals before trusting ANY rollup")
record_script_check(fails, "only TOTAL is flagged with the expected report format", out == [expected_line])
record_script_check(fails, "clean day → no lines", anomaly.lines({"OpenAI batch": days([10] * 8, 10)}, T) == [])

# ── wiring guard: the daily report actually runs the check ──
import contextlib
import datetime
import io
from types import SimpleNamespace
from unittest.mock import patch
from spendguard import budget, calibrate, gate, learn, ledger_sync, realized, report, review

_today = datetime.datetime.now(datetime.timezone.utc).date()
_report_history = {(_today - datetime.timedelta(days=offset)).isoformat(): 10.0 for offset in range(1, 9)}
_report_history[_today.isoformat()] = 100.0
report._fetch_sources_concurrently = lambda month_start: (_report_history, 0, {}, {}, {}, None)
gate.realtime_by_day = lambda since=None: ({}, {})
ledger_sync._compute = lambda since=None: {"leak": 0.0}
ledger_sync.leak_line = lambda since=None: ""
budget.meta_spent_since = lambda since: 0.0
realized.sync_to_guarded = lambda: {"synced_usd": 0.0, "intents": 0}
review.auto_fresh = lambda: {"ran": False}
calibrate.pair = lambda: {"paired": 0}
calibrate.push_shared = lambda: {"accepted": 0}
calibrate.fetch_shared = lambda: {"cells": 0}
learn.insights = lambda min_conf=0.7: []
_report_out = io.StringIO()
with patch.object(anomaly, "lines", wraps=anomaly.lines) as _anomaly_lines_spy:
    with contextlib.redirect_stdout(_report_out):
        _report_rc = report.generate_report(SimpleNamespace(alert_threshold=None))
record_script_check(fails, "report.generate_report emits anomaly lines for anomalous data",
   _report_rc == 0 and _anomaly_lines_spy.call_count == 1
   and all(line in _report_out.getvalue().splitlines() for line in
           anomaly.lines(_anomaly_lines_spy.call_args.args[0], _anomaly_lines_spy.call_args.args[1])))
_real_anomaly_lines = anomaly.lines
anomaly.lines = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("anomaly unavailable"))
try:
    _fallback_out = io.StringIO()
    with contextlib.redirect_stdout(_fallback_out):
        _fallback_rc = report.generate_report(SimpleNamespace(alert_threshold=None))
finally:
    anomaly.lines = _real_anomaly_lines
record_script_check(fails, "report.generate_report degrades explicitly when anomaly checking fails",
   _fallback_rc == 0 and "  ⚠ anomaly check could not run — status UNKNOWN, not clean" in _fallback_out.getvalue().splitlines())

print(("[OK]" if not fails else "[FAIL]") + " anomaly: %d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
