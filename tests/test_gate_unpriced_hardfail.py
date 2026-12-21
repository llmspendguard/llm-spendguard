"""Offline guard: unmappable realtime models require an explicit unpriced override."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gate-unpriced-hardfail-")
import os
import sys
import tempfile
from unittest.mock import patch

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-unpriced-hardfail-")
os.environ["SPENDGUARD_NO_AUTOINSTALL"] = "1"
os.environ["TEST_ISOLATED"] = "1"
os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
# A startup hook may have imported another checkout before isolation was configured.
for name in list(sys.modules):
    if name == "spendguard" or name.startswith("spendguard."):
        del sys.modules[name]

from spendguard import gate, pricing  # noqa: E402

fails = []


def ck(label, condition, detail=""):
    print(f"  [{'OK' if condition else 'FAIL'}] {label}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        fails.append(label)


model = "totally-unknown-hardfail-test"
for forced in (False, True):
    with patch.dict(os.environ, {"GATE_ALLOW": "1", "GATE_FORCE": "1" if forced else "0"}), \
         patch.object(pricing, "realtime_cost", side_effect=pricing.PriceUnknownError(model)), \
         patch.object(gate, "_log") as logged:
        try:
            gate._rt_precheck("openai", model, 100, 10)
        except gate.RealtimeEstimateUnavailable as exc:
            ck("unknown refusal names its cause", not forced and "PriceUnknownError" in str(exc))
        else:
            ck("only force admits unknown pricing", forced)
        ck("unpriced decision recorded", logged.call_args.args[0]["decision"] ==
           ("estimate_unavailable_override" if forced else "estimate_unavailable_refused"))

with patch.dict(os.environ, {"GATE_FORCE": "0"}), \
     patch.object(pricing, "realtime_cost", return_value=0.0), \
     patch.object(gate, "_rt_precheck_usd") as precheck:
    gate._rt_precheck("openai", model, 100, 10)
    ck("priced model reaches cap check", precheck.called)

print(f"\n{'[FAIL]' if fails else 'OK'} test_gate_unpriced_hardfail: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
