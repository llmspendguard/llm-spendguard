"""gate.py — the realtime-by-day aggregation + the `spendguard` gate CLI surface (status/doctor/off/on). The core
enforcement DECISIONS are covered by test_gate.py; this covers the reporting + control surface (the biggest still-
uncovered block). Offline, isolated home. Script-style."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gate-cli-")
import os, sys, tempfile, json

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-gatecli-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from _script_checks import record_script_check
from _runner_budget_calibration import measure_isolated_runner_budget_scale

_, runner_budget_scale = measure_isolated_runner_budget_scale()
from spendguard import gate
# realtime_by_day + the RT_LOG it reads moved to the Spend Capture context; gate still exposes
# realtime_by_day through the admission seam (gate.resolve_realtime_by_day). Write the log at the exact
# path the moved function reads (_rtrec.RT_LOG, the config RT_LOG constant it imports).
from spendguard.generate.spend_capture import realtime_spend_recorder as _rtrec

fails = []
DOCTOR_EXPECTED_SECONDS = 2.0
DOCTOR_SCHEDULER_CUSHION = 15
DOCTOR_PROMPTNESS_SECONDS = DOCTOR_EXPECTED_SECONDS * DOCTOR_SCHEDULER_CUSHION

# ── realtime_by_day: empty when no log, then aggregates by day + by model, honoring `since` ──
record_script_check(fails, "realtime_by_day: no log file → ({}, {})", gate.realtime_by_day() == ({}, {}))

os.makedirs(os.path.dirname(_rtrec.RT_LOG), exist_ok=True)
with open(_rtrec.RT_LOG, "w") as f:
    for r in [{"day": "2026-06-01", "cost": 1.50, "model": "gpt-5.5"},
              {"day": "2026-06-01", "cost": 0.50, "model": "claude-opus-4-8"},
              {"day": "2026-06-02", "cost": 2.00, "model": "gpt-5.5"},
              "",                                              # blank line → skipped
              "{not json}"]:                                  # malformed → skipped, no crash
        f.write((json.dumps(r) if isinstance(r, dict) else r) + "\n")

by_day, by_model = gate.realtime_by_day()
record_script_check(fails, "realtime_by_day: by_day sums per day", abs(by_day.get("2026-06-01", 0) - 2.0) < 1e-9 and abs(by_day.get("2026-06-02", 0) - 2.0) < 1e-9)
record_script_check(fails, "realtime_by_day: by_model sums per model", abs(by_model.get("gpt-5.5", 0) - 3.5) < 1e-9 and abs(by_model.get("claude-opus-4-8", 0) - 0.5) < 1e-9)
record_script_check(fails, "realtime_by_day: malformed/blank lines are skipped, not fatal", "?" not in by_model or by_model.get("?", 0) == 0)
since = gate.realtime_by_day(since="2026-06-02")[0]
record_script_check(fails, "realtime_by_day: `since` filters earlier days out", "2026-06-01" not in since and abs(since.get("2026-06-02", 0) - 2.0) < 1e-9)

# ── _cli off/on toggles the persistent flag; status returns 0 ──
record_script_check(fails, "_cli('off') writes the kill-switch flag → gate disabled", gate._cli("off") == 0 and gate._disabled() is True and os.path.exists(gate.FLAG))
record_script_check(fails, "_cli('on') clears the flag → gate enabled", gate._cli("on") == 0 and gate._disabled() is False and not os.path.exists(gate.FLAG))
record_script_check(fails, "_cli('status') returns 0 (prints the enforcement report)", gate._cli("status") == 0)
record_script_check(fails, "_cli() default is status, returns 0", gate._cli() == 0)

# ── doctor is a HEALTH CHECK: fast, cached leak verdict, honest UNKNOWN (incident #25) ──
import io
import time
import contextlib
from spendguard import ledger_sync, setup
from spendguard import metadata_audit as _ma
from spendguard.manage.admission import gate as admission_gate
from unittest.mock import patch

buf = io.StringIO()
t0 = time.monotonic()
unchecked_judge = {"kind": "warning", "source": "eval judge", "reason": "no recorded state"}
with (patch.object(setup, "_startup_gate_active", return_value=True),
      patch.object(admission_gate, "_report_doctor_eval_judge_policy", return_value=unchecked_judge),
      contextlib.redirect_stdout(buf)):
    rc = gate._cli("doctor")
took = time.monotonic() - t0
record_script_check(fails, "_cli('doctor') reports unchecked eval judge as WARN",
                    rc == 0 and "readiness : WARN" in buf.getvalue())
failed_judge = {"kind": "failure", "source": "eval judge", "reason": "recorded failure"}
failed_buf = io.StringIO()
with (patch.object(setup, "_startup_gate_active", return_value=True),
      patch.object(admission_gate, "_report_doctor_eval_judge_policy", return_value=failed_judge),
      contextlib.redirect_stdout(failed_buf)):
    failed_rc = gate._cli("doctor")
record_script_check(fails, "_cli('doctor') returns nonzero for a recorded judge failure",
                    failed_rc != 0 and "readiness : FAIL" in failed_buf.getvalue())
record_script_check(fails, "doctor completes within the scheduling-tolerant hang guard", took < DOCTOR_PROMPTNESS_SECONDS * runner_budget_scale)
record_script_check(fails, "no cache → leak status reads UNKNOWN (never a silent skip)", "UNKNOWN" in buf.getvalue())

# a prior report/reconcile computed the leak line → doctor reuses it WITH ITS AGE
ledger_sync._compute = lambda since=None: {"post_p": 100.0, "leak": 0.0, "capture_rate": 95.0,
                                           "pre_ledger": 0.0, "coverage": 100.0, "cutoff": "2026-06-01"}
line = ledger_sync.leak_line()
record_script_check(fails, "leak_line persists its verdict as a byproduct", line and ledger_sync._leak_cache_path().exists())
got = ledger_sync.cached_leak_line()
record_script_check(fails, "cached_leak_line returns (line, age)", got and got[0] == line and got[1] < 60)
buf2 = io.StringIO()
with patch.object(setup, "_startup_gate_active", return_value=True), contextlib.redirect_stdout(buf2):
    gate._cli("doctor")
record_script_check(fails, "doctor shows the CACHED dollar coverage with its age", "as of" in buf2.getvalue() and line in buf2.getvalue() and "dollar coverage of priced batches" in line)
record_script_check(fails, "doctor SURFACES price-table freshness (pricing.freshness was computed but shown nowhere before)",
   "pricing" in buf2.getvalue() and "verified" in buf2.getvalue())
buf3 = io.StringIO()
with (patch.object(setup, "_startup_gate_active", return_value=True),
      patch.object(_ma, "backbone_health", return_value={"ok": True, "cache": {"present": True, "models": 1, "age_days": 0, "ok": True}, "drift": [], "unknown": [], "capabilities": {}}),
      contextlib.redirect_stdout(buf3)):
    gate._cli("doctor", live=True)
record_script_check(fails, "doctor --live forces the full computation", line in buf3.getvalue() and "as of" not in buf3.getvalue())

# A stale cached verdict identifies its absent background owner and its declared installer.
from pathlib import Path
from spendguard.platform import fleet as doctor_fleet
from spendguard.platform import host_scheduler_boundary as doctor_scheduler
import plistlib
import spendguard
assert Path(spendguard.__file__).resolve().is_relative_to(Path(__file__).resolve().parents[1] / "src")
_refresh_job = next(job for job in doctor_fleet.periodic_launchd_job_registry()
                    if job["Label"] == doctor_fleet.LEAK_CACHE_REFRESH_LAUNCHD_LABEL)
_cache_path = ledger_sync._leak_cache_path()
_cache_path.write_text(json.dumps({"line": "old verdict", "ts": time.time() - ledger_sync.LEAK_CACHE_STALE_AFTER_SECONDS - 1}))
_refresh_plist = doctor_scheduler.host_scheduler_redirect() / (_refresh_job["Label"] + ".plist")
_refresh_plist.unlink(missing_ok=True)
def capture_doctor_ledger_fixture():
    output = io.StringIO()
    with patch.object(setup, "_startup_gate_active", return_value=True), contextlib.redirect_stdout(output):
        gate._cli("doctor")
    return next(line for line in output.getvalue().splitlines() if "ledger    :" in line)
_missing_owner_line = capture_doctor_ledger_fixture()
record_script_check(fails, "stale ledger names declared missing owner installer",
                    _refresh_job.get("InstallCommand", "<declaration missing InstallCommand>") in _missing_owner_line)
_refresh_plist.write_bytes(plistlib.dumps({"Label": _refresh_job["Label"], "ProgramArguments": [sys.executable]}))
_present_owner_line = capture_doctor_ledger_fixture()
record_script_check(fails, "stale ledger with installed owner retains doctor --live wording",
                    "doctor --live" in _present_owner_line)
_refresh_plist.unlink()

# ── GUARD (deterministic, not a timing proxy): the DEFAULT doctor path must NOT run the networked metadata
# backbone audit — its capability-completeness leg reaches the org /v1/models — only `--live` does. The timing check
# above only caught this when that server happened to be slow; a fast/absent server let the live-pull-on-default
# regression ship unseen. So assert the CALL itself, independent of wall-clock (CLAUDE.md #0c: when a rule keeps
# breaking, the guard was blind to the defect — widen it to see the defect, not a proxy for it).
_bh = {"n": 0}
_orig_bh = _ma.backbone_health


def _spy_backbone(*a, **k):
    _bh["n"] += 1
    return {"ok": True, "cache": {"present": True, "models": 2500, "age_days": 1, "ok": True},
            "drift": [], "unknown": [], "capabilities": {}}


_ma.backbone_health = _spy_backbone
try:
    with patch.object(setup, "_startup_gate_active", return_value=True), contextlib.redirect_stdout(io.StringIO()):
        gate._cli("doctor")                       # DEFAULT path
    record_script_check(fails, "default doctor does NOT run the networked backbone audit (no live pull)", _bh["n"] == 0)
    with patch.object(setup, "_startup_gate_active", return_value=True), contextlib.redirect_stdout(io.StringIO()):
        gate._cli("doctor", live=True)            # --live path
    record_script_check(fails, "`doctor --live` DOES run the full backbone audit", _bh["n"] >= 1)
finally:
    _ma.backbone_health = _orig_bh

print(("\n[FAIL] " if fails else "\n[OK] ") + f"gate_cli: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
