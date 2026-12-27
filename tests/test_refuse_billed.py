"""adapters no_metered_fallback (the engine behind `lanes --bulk --refuse-billed`), post the capability/failover work.
Guards _call_once directly, on STRUCTURAL signals (which branch produced the row), never a substring of the error prose:

  • a TASK miss — the lane RAN but returned no usable text, with NO error (_lane_reason='empty') — is refused under
    refuse_billed: the row is attributed to the LANE (executor is the lane), carries no cost and no text, and the
    metered API is never reached. Paying metered to retry a task the free lane found unsuitable is what refuse_billed
    opts out of.
  • a lane that is DOWN is also refused: --refuse-billed is now the explicit, literal $0-or-fail opt-in. The default
    ensure-success path still exhausts measured-good free lanes and then meters, but this flag never does.

Offline: the lane is stubbed to miss/err, the metered key and reactive substitute are stubbed out — no network, no spend.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-refuse-billed-")
import os
import sys
import tempfile

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-refuse-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard import adapters, config, lane_balance                                  # noqa: E402


def ck(name, cond):
    ok = bool(cond)
    print(("  [OK] " if ok else "  [FAIL] ") + name)
    return [] if ok else [name]


fails = []


class _EmptyLane:
    """A TASK miss: the lane RAN but returned no usable text, with NO error — the case refuse_billed suppresses ($0)."""
    TIMEOUT_S = 300

    @staticmethod
    def run_prompt(prompt, system=None, model=None, timeout=None, reasoning=None, max_tokens=None, **_kw):
        return {"text": "", "error": None}


class _DownLane:
    """A lane DOWN: the executor returned an ERROR — infra failure that must fail over even under refuse_billed."""
    TIMEOUT_S = 300

    @staticmethod
    def run_prompt(prompt, system=None, model=None, timeout=None, reasoning=None, max_tokens=None, **_kw):
        return {"error": "lane down (test)"}


adapters._lane_too_big = lambda lane, prompt: False
adapters._lane_model_cooling = lambda lane, model: False
config.api_key = lambda env: None                          # metered leg fails fast (no key) — offline, no spend
lane_balance.quality_equivalent_free_substitutes = lambda intent, model, excluded=None, prompt=None, system=None: []
# The lane-down SURFACE is now OPERATOR-opt-in (advisor.lane_call_alerts) — a consumer never sees it on the call path
# (guarded by test_lane_alerts_default_off). This test probes that surface AS the structural proof of the down→ladder
# branch, so it runs as an OPERATOR would: alerts ON. (A task miss still does not surface — that is the point below.)
_orig_cfg = config._cfg_get
config._cfg_get = lambda s, k, d=None: ("on" if (s, k) == ("advisor", "lane_call_alerts") else _orig_cfg(s, k, d))

print("-- a TASK miss (ran, empty, NO error) under refuse_billed → $0 refusal on the LANE, metered never reached --")
adapters._lane_for = lambda prov: ("gemini", _EmptyLane)
adapters._lane_announce._at.clear()
try:
    adapters._call_once("gemini:g-low", "hi", max_tokens=100, no_metered_fallback=True)
except Exception as empty_refusal:
    from spendguard.manage.admission.spend_refusal_error import MeteredCallRefused
    empty_refused_deliberately = isinstance(empty_refusal, MeteredCallRefused)
else:
    empty_refused_deliberately = False
fails += ck("task miss + refuse_billed raises the deliberate refusal", empty_refused_deliberately)
fails += ck("...and a task miss is NOT surfaced as a lane-down", "gemini" not in adapters._lane_announce._at)

print("\n-- a DOWN lane (executor error) under refuse_billed → still $0-refused --")
adapters._lane_for = lambda prov: ("gemini", _DownLane)
adapters._lane_announce._at.clear()
try:
    adapters._call_once("gemini:g-low", "hi", max_tokens=100, no_metered_fallback=True)
except Exception as down_refusal:
    down_refused_deliberately = isinstance(down_refusal, MeteredCallRefused)
else:
    down_refused_deliberately = False
fails += ck("down lane + refuse_billed does not emit a metered-fallback alert",
            "gemini" not in adapters._lane_announce._at)
fails += ck("...and raises the deliberate refusal", down_refused_deliberately)

print(f"\n{'[FAIL]' if fails else 'OK'} test_refuse_billed: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
