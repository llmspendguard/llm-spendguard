"""Offline regression checks for binding evals to the exact tested sample."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-eval-test-identity-binding-")
import os
import sqlite3
import threading
import time
from unittest import mock

assert os.environ.get("SPENDGUARD_HOME"), "set an isolated SPENDGUARD_HOME before interpreter startup"
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")

from spendguard import bulkgate, config  # noqa: E402
from spendguard.manage.admission import sample_judging  # noqa: E402

LEGACY_SIGNATURE = "legacy-eval-binding"
REPLACED_SIGNATURE = "replacement-eval-binding"
LATE_SIGNATURE = "late-eval-binding"
NO_TEST_SIGNATURE = "no-test-eval-binding"
BAR = "Each output satisfies its input."
MODEL = "offline-judge"

# DDL from the previous release, after its additive migrations and before test identities existed.
with sqlite3.connect(config.db_path()) as db:
    db.execute("""CREATE TABLE gate_ledger (
        sig TEXT PRIMARY KEY, model TEXT, estimated_at REAL, est_usd REAL, est_count INTEGER,
        tested_at REAL, test_n INTEGER, verified INTEGER, updated_at REAL,
        contract TEXT, contract_hash TEXT, data_sig TEXT, test_parsed INTEGER,
        test_salvaged INTEGER, test_failed INTEGER, test_failure TEXT, eval_at REAL,
        eval_bar TEXT, eval_verdict INTEGER, eval_score REAL, eval_note TEXT,
        eval_model TEXT, eval_method TEXT, eval_calls INTEGER, eval_failure TEXT, est_usd_nano INTEGER)""")
    now = time.time()
    db.execute("INSERT INTO gate_ledger (sig,model,estimated_at,tested_at,verified,eval_at,eval_bar,eval_verdict) "
               "VALUES (?,?,?,?,?,?,?,?)", (LEGACY_SIGNATURE, MODEL, now, now, 1, now, BAR, 1))

failures = []

def check_binding(label, condition):
    print(("PASS " if condition else "FAIL ") + label)
    if not condition:
        failures.append(label)

legacy = bulkgate.gate_status(LEGACY_SIGNATURE)
check_binding("legacy verdict is rejected with binding reason", not legacy["fresh"] and
              "eval method or test binding missing/mismatched" in legacy["reason"])
with bulkgate._lock:
    bulkgate._gate_db().execute("UPDATE gate_ledger SET eval_method=? WHERE sig=?", ("whole", LEGACY_SIGNATURE))
    bulkgate._gate_db().commit()
check_binding("unbound legacy verdict is rejected", not bulkgate.gate_status(LEGACY_SIGNATURE)["fresh"])
bulkgate.record_eval(LEGACY_SIGNATURE, BAR, True)
check_binding("new direct verdict binds migrated current test", bulkgate.gate_status(LEGACY_SIGNATURE)["fresh"])

bulkgate.record_estimate(REPLACED_SIGNATURE, MODEL, None, 1)
bulkgate.record_tested(REPLACED_SIGNATURE, 1, data_sig="first")
bulkgate.record_eval(REPLACED_SIGNATURE, BAR, True)
with bulkgate._lock:
    direct_method, direct_binding, current_test = bulkgate._gate_db().execute(
        "SELECT eval_method, eval_test_identity, test_identity FROM gate_ledger WHERE sig=?",
        (REPLACED_SIGNATURE,)).fetchone()
check_binding("direct public verdict records caller method and current test identity",
              direct_method == "caller_supplied" and bool(current_test) and direct_binding == current_test)
check_binding("direct public verdict satisfies current test", bulkgate.gate_status(REPLACED_SIGNATURE)["fresh"])
bulkgate.record_tested(REPLACED_SIGNATURE, 1, data_sig="second")
check_binding("replacement test invalidates prior eval", not bulkgate.gate_status(REPLACED_SIGNATURE)["fresh"])

bulkgate.record_estimate(NO_TEST_SIGNATURE, MODEL, None, 1)
bulkgate.record_eval(NO_TEST_SIGNATURE, BAR, True)
check_binding("direct verdict without a test cannot authorize a run", not bulkgate.gate_status(NO_TEST_SIGNATURE)["fresh"])
bulkgate.record_tested(NO_TEST_SIGNATURE, 1)
check_binding("test recorded after unbound verdict cannot authorize a run", not bulkgate.gate_status(NO_TEST_SIGNATURE)["fresh"])

bulkgate.record_estimate(LATE_SIGNATURE, MODEL, None, 1)
bulkgate.record_tested(LATE_SIGNATURE, 1, data_sig="first")
started, finish = threading.Event(), threading.Event()

def delayed_judge(*args):
    started.set()
    finish.wait()
    args[-3](LATE_SIGNATURE, BAR, True, method="whole")
    return {"pass": True}

with mock.patch.object(sample_judging, "_run_whole_sample_eval", delayed_judge), \
     mock.patch.object(bulkgate._execution_accessors, "resolve_output_budget", return_value=1):
    worker = threading.Thread(target=bulkgate.eval_job, args=(LATE_SIGNATURE, BAR, ["first"]))
    worker.start()
    started.wait()
    bulkgate.record_tested(LATE_SIGNATURE, 1, data_sig="second")
    finish.set()
    worker.join()
check_binding("late eval cannot authorize replacement test", not bulkgate.gate_status(LATE_SIGNATURE)["fresh"])

bulkgate.record_eval(LATE_SIGNATURE, BAR, True, method="whole")
with mock.patch.object(bulkgate._execution_accessors, "resolve_output_budget", side_effect=RuntimeError("offline resolver error")):
    try:
        failed_setup = bulkgate.eval_job(LATE_SIGNATURE, BAR, ["second"])
    except RuntimeError:
        failed_setup = {}
check_binding("setup error returns and records failing verdict", failed_setup.get("pass") is False and
              not bulkgate.gate_status(LATE_SIGNATURE)["fresh"] and
              bool(bulkgate.gate_status(LATE_SIGNATURE)["eval_failure"]))
bulkgate.record_eval(LATE_SIGNATURE, BAR, True, method="whole")
with mock.patch.object(bulkgate, "_gate_test_identity", side_effect=RuntimeError("offline identity error")):
    failed_identity = bulkgate.eval_job(LATE_SIGNATURE, BAR, ["second"])
check_binding("identity error returns and records failing verdict", failed_identity.get("pass") is False and
              not bulkgate.gate_status(LATE_SIGNATURE)["fresh"] and
              bool(bulkgate.gate_status(LATE_SIGNATURE)["eval_failure"]))
bulkgate.record_eval(LATE_SIGNATURE, BAR, True, method="whole")
with mock.patch.object(sample_judging, "_run_whole_sample_eval", side_effect=RuntimeError("offline runner escape")), \
     mock.patch.object(bulkgate._execution_accessors, "resolve_output_budget", return_value=1):
    try:
        escaped_runner = bulkgate.eval_job(LATE_SIGNATURE, BAR, ["second"])
    except RuntimeError:
        escaped_runner = {}
check_binding("escaped runner error records failing verdict", escaped_runner.get("pass") is False and
              not bulkgate.gate_status(LATE_SIGNATURE)["fresh"] and
              bool(bulkgate.gate_status(LATE_SIGNATURE)["eval_failure"]))
bulkgate.record_eval(LATE_SIGNATURE, BAR, True, method="whole")
try:
    bulkgate.eval_job(LATE_SIGNATURE, "", ["second"])
except ValueError:
    pass
else:
    failures.append("empty bar must raise")
check_binding("empty bar invalidates previous pass", not bulkgate.gate_status(LATE_SIGNATURE)["fresh"])

if failures:
    raise SystemExit(1)
