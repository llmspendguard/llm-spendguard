"""calibrate.predict_cost must make a NO-empirical-output quote LOUD, not silent.

When there is no learned fill AND no out-per-in for a (label, model), the output side — the DOMINANT cost term — falls
back to the caller's raw est_out_max (basis='cap', n_obs=0). That silent assumed-output is how a quote was handed to a
human 4.5x low (measured: 56 real out-tok/item vs an assumed 10). predict_cost now returns a `warning` (and warns once
to stderr) in that case, while STILL returning the number (a usable floor). Offline + hermetic: an empty ledger under an
isolated SPENDGUARD_HOME, so every cell is no-history.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-predict-cost-output-basis-warning-")
import os
import sys
import tempfile

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-predict-warn-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from _script_checks import record_script_check
from spendguard import calibrate   # noqa: E402

fails = []



# no history anywhere (empty ledger) + a caller est_out_max → basis 'cap', output ASSUMED → must be LOUD.
r = calibrate.predict_cost("zzz-no-history-intent", n=10, model="gpt-5.5", transport="realtime",
                           est_in_tokens=100, est_out_max=10)
record_script_check(fails, "basis is 'cap' (no learned fill / out-per-in for this cell)", r["basis"] == "cap")
record_script_check(fails, "n_obs is 0", r["n_obs"] == 0)
record_script_check(fails, "a warning is returned, not silent", isinstance(r.get("warning"), str) and "ASSUMED" in r["warning"])
record_script_check(fails, "the warning names the assumed est_out_max", "est_out_max=10" in (r.get("warning") or ""))
record_script_check(fails, "the $ is STILL returned (a usable floor, not a raise)", isinstance(r["p50_usd"], (int, float)) and r["p50_usd"] > 0)

# the OTHER no-history shape: no est_out_max AND no history → still a LOUD failure (raises), never a silent zero-output quote.
raised = False
try:
    calibrate.predict_cost("zzz-no-history-intent", n=10, model="gpt-5.5", transport="realtime", est_in_tokens=100)
except ValueError:
    raised = True
record_script_check(fails, "no est_out_max + no history → raises (loud), never a silent zero-output quote", raised)

print(f"\n{'[FAIL]' if fails else 'OK'} test_predict_cost_output_basis_warning: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
