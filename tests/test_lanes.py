"""Subscription-lane ACTIVATION surface (lanes.py) — any user who sets advisor.executor to a plan lane must
be TOLD what activates it (init + doctor print this; `spendguard lanes --probe` verifies live). Key honesty
rule under test: a macOS keychain item alone reads 'unknown', never 'ok' — it can belong to the desktop app
while the CLI is logged out (the live 2026-07-16 lesson). Offline: CLIs + auth artifacts stubbed.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lanes-")
import os, sys, tempfile, threading
if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-lanes-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from pathlib import Path
from _script_checks import record_script_check
from spendguard import lanes, subscription_exec, codex_exec, antigravity_exec, zai_exec, kimi_exec, grok_exec
from spendguard import lane_registry   # the ONE lane data table (a submodule import, like lane_catalog elsewhere)
from spendguard import config          # re-exports CLI_TEST_OFFLINE_ENVIRONMENT_KEY, the offline-guard SSOT
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

fails = []


tmp = Path(tempfile.mkdtemp(prefix="lanes-artifacts-"))
# DATA-DRIVEN isolation: repoint each lane's login artifact(s) in the ONE registry at controlled temp paths, so no
# suite reads the host's real login and the host's real CLI (kimi IS installed here) can't leak into an offline check.
_CLAUDE = tmp / "claude-creds.json"
_CODEX = tmp / "codex-auth.json"
_GEMINI = tmp / "gemini-creds.json"
_KIMI = tmp / "kimi-creds"
_GROK = tmp / "grok-creds.json"
lane_registry.lane_spec("claude-code")["creds"] = (_CLAUDE,)
lane_registry.lane_spec("codex")["creds"] = (_CODEX,)
lane_registry.lane_spec("gemini")["creds"] = (tmp / "antigravity-oauth-token", _GEMINI)   # BOTH agy artifacts controlled
lane_registry.lane_spec("kimi-code")["creds"] = (_KIMI,)
lane_registry.lane_spec("grok")["creds"] = (_GROK,)   # grok cache file IS present on this dev host → repoint to temp

print("-- grok reasoning effort: lane default and explicit pins reach the CLI --")
UNSUPPORTED_GROK_OUTPUT_TOKEN_REQUEST = 123
grok_commands = []
real_grok_bin = grok_exec._bin
real_grok_subprocess_run = grok_exec.run_owned_lane_subprocess
grok_exec._bin = lambda: "/fake/grok"
grok_exec.run_owned_lane_subprocess = lambda command, **kwargs: (
    grok_commands.append(command) or type("R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()
)
# subprocess.run is stubbed above, so no real CLI launches here; lift the suite's offline guard ONLY around these
# two stubbed calls so the real run_prompt command-build (which calls config.lane_exec_env) runs without
# refuse_isolated_cli_launch() firing. Same sanctioned pattern as test_lane_runtime_path_and_probe_heal.py.
with patch.dict(os.environ):
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    default_grok_result = grok_exec.run_prompt("prompt", max_tokens=UNSUPPORTED_GROK_OUTPUT_TOKEN_REQUEST)
    high_grok_result = grok_exec.run_prompt("prompt", reasoning="high")
grok_exec._bin = real_grok_bin
grok_exec.run_owned_lane_subprocess = real_grok_subprocess_run
grok_quirk = lane_registry.reasoning_quirk("grok")
record_script_check(fails, "grok omitted effort uses the lane's low default",
   grok_commands[0][grok_commands[0].index(grok_exec.GROK_REASONING_FLAG):][:2]
   == [grok_exec.GROK_REASONING_FLAG, "low"] and default_grok_result.get("error") is None)
record_script_check(fails, "grok explicit high effort reaches the CLI",
   grok_commands[1][grok_commands[1].index(grok_exec.GROK_REASONING_FLAG):][:2]
   == [grok_exec.GROK_REASONING_FLAG, "high"] and high_grok_result.get("error") is None)
record_script_check(fails, "grok lane declares param reasoning with a low default",
   grok_quirk["style"] == "param" and grok_quirk["default"] == "low")
record_script_check(fails, "grok documents its unsupported output-token cap",
   "no output-cap flag" in grok_exec.run_prompt.__doc__)

print("-- executor=api: nothing enabled, summary stays silent --")
os.environ["SPENDGUARD_ADVISOR_EXECUTOR"] = "api"
record_script_check(fails, "no lanes enabled", not any(ln["enabled"] for ln in lanes.lanes_status()["lanes"]))
record_script_check(fails, "summary is empty (nothing to nag about)", lanes.lane_summary_lines() == [])

print("-- pool + missing CLIs: every enabled lane says exactly how to activate --")
os.environ["SPENDGUARD_ADVISOR_EXECUTOR"] = "pool"
subscription_exec._bin = lambda: None
codex_exec._bin = lambda: None
antigravity_exec._bin = lambda: None
kimi_exec._bin = lambda: None                       # kimi CLI is installed on this dev host → stub it missing here
grok_exec._bin = lambda: None                       # grok CLI is installed on this dev host → stub it missing here
zai_exec._key = lambda: None                        # key-based lane: no key → unconfigured
s = lanes.lanes_status()
byln = {ln["lane"]: ln for ln in s["lanes"]}
record_script_check(fails, "every lane enabled under pool", all(ln["enabled"] for ln in s["lanes"]))
record_script_check(fails, "zai lane is SURFACED alongside the CLI lanes (not skipped for lacking a binary)", "zai-coding" in byln)
record_script_check(fails, "every unconfigured lane names an activation step", all(ln["activate"] for ln in s["lanes"]))
lines = lanes.lane_summary_lines()
record_script_check(fails, "summary shows inactive lanes + the API-fallback consequence",
   any("🔴 inactive" in l for l in lines) and any("fall back to the metered API" in l for l in lines))

print("-- CLI present, auth artifacts drive the verdict --")
subscription_exec._bin = lambda: "/fake/claude"
codex_exec._bin = lambda: "/fake/codex"
antigravity_exec._bin = lambda: "/fake/agy"
kimi_exec._bin = lambda: "/fake/kimi"
grok_exec._bin = lambda: "/fake/grok"
zai_exec._key = lambda: None                                        # key-based lane still unconfigured here
lane_registry.lane_spec("claude-code")["keychain"] = "spendguard-test-no-such-service"   # keychain lookup must MISS
s = {ln["lane"]: ln for ln in lanes.lanes_status()["lanes"]}
record_script_check(fails, "claude: no artifact → missing + /login step",
   s["claude-code"]["auth"] == "missing" and "/login" in s["claude-code"]["activate"])
record_script_check(fails, "codex: no auth.json → missing + sign-in step",
   s["codex"]["auth"] == "missing" and "ChatGPT" in s["codex"]["activate"])
record_script_check(fails, "gemini: no creds → missing + Google sign-in step",
   s["gemini"]["auth"] == "missing" and "Google" in s["gemini"]["activate"])
record_script_check(fails, "zai: key-based → no key makes it missing, independent of any _bin/creds",
   s["zai-coding"]["auth"] == "missing" and s["zai-coding"]["cli"] is None and bool(s["zai-coding"]["activate"]))
record_script_check(fails, "kimi: CLI present but no login artifact → missing + /login step",
   s["kimi-code"]["auth"] == "missing" and "/login" in s["kimi-code"]["activate"])
_CODEX.write_text("{}")
_CLAUDE.write_text("{}")
_GEMINI.write_text("{}")
_KIMI.write_text("{}")                                             # kimi login artifact now present
_GROK.write_text("{}")                                             # grok login artifact now present
zai_exec._key = lambda: "zai-test-key"                              # the plan key now resolves — the ONLY change for zai
s = {ln["lane"]: ln for ln in lanes.lanes_status()["lanes"]}
record_script_check(fails, "auth artifacts present → all lanes ok, no activation steps",
   all(s[l]["auth"] == "ok" for l in ("claude-code", "codex", "gemini", "zai-coding", "kimi-code"))
   and all(s[l]["activate"] is None for l in ("claude-code", "codex", "gemini", "zai-coding", "kimi-code")))
record_script_check(fails, "summary shows ready lanes", all("🟢 ready" in l for l in lanes.lane_summary_lines()[1:-1]))
record_script_check(fails, "key lane renders ready WITHOUT a binary path (key-based, not a CLI)",
   any("zai-coding" in l and "🟢 ready" in l and "/" not in l for l in lanes.lane_summary_lines()))

print("-- keychain-only is NEVER 'ok' (desktop-app item ≠ CLI login) --")
_CLAUDE.unlink()
real_run = lanes.subprocess.run
lanes.subprocess.run = lambda *a, **k: type("R", (), {"returncode": 0})()   # keychain item "exists"
if sys.platform == "darwin":
    record_script_check(fails, "keychain hit without creds file → unknown, probe suggested",
       {ln["lane"]: ln for ln in lanes.lanes_status()["lanes"]}["claude-code"]["auth"] == "unknown")
else:
    print("  (skip: keychain check is darwin-only)")
lanes.subprocess.run = real_run

print("-- probe: routes each enabled lane through its CLI; disabled lanes skipped --")
probe_seen = {}
def _claude_probe(p, system=None, model=None, timeout=None):
    probe_seen["claude_model"] = model
    return {"text": "OK", "in_tok": 5, "out_tok": 2, "latency": 1.2, "error": None}
subscription_exec.run_prompt = _claude_probe
codex_exec.run_prompt = lambda p, system=None, model=None, timeout=None: {"error": "plan window exhausted"}
antigravity_exec.run_prompt = lambda p, system=None, model=None, timeout=None: {"error": "no agy in test"}
zai_exec.run_prompt = lambda p, system=None, model=None, timeout=None: {"text": "OK", "in_tok": 3, "out_tok": 1, "latency": 0.4, "error": None}
kimi_exec.run_prompt = lambda p, system=None, model=None, timeout=None, reasoning=None, max_tokens=None: {"text": "OK", "in_tok": 4, "out_tok": 1, "latency": 0.5, "error": None}
grok_exec.run_prompt = lambda p, system=None, model=None, timeout=None, reasoning=None, max_tokens=None: {"text": "OK", "in_tok": 4, "out_tok": 1, "latency": 0.5, "error": None}
probe_record_threads = []
original_record_probe = lanes._record_probe
def _record_probe_with_thread_evidence(lane, ok):
    probe_record_threads.append(threading.get_ident())
    original_record_probe(lane, ok)
lanes._record_probe = _record_probe_with_thread_evidence
res = {r["lane"]: r for r in lanes.probe()}
lanes._record_probe = original_record_probe
record_script_check(fails, "probe evidence writes are serialized by the caller",
   bool(probe_record_threads) and all(t == threading.get_ident() for t in probe_record_threads))
record_script_check(fails, "live lane reports ok", res["claude-code"]["ok"] and res["claude-code"]["text"] == "OK")
record_script_check(fails, "probe pins an explicit cheap tier (immune to a stale CLI default model)",
   probe_seen["claude_model"] == "haiku")
record_script_check(fails, "dead lane reports its error", not res["codex"]["ok"] and "window" in res["codex"]["error"])
record_script_check(fails, "key lane (zai) probes through run_prompt like the CLI lanes", res["zai-coding"]["ok"])
record_script_check(fails, "kimi lane probes through run_prompt like the other CLI lanes", res["kimi-code"]["ok"])
s2 = {ln["lane"]: ln for ln in lanes.lanes_status()["lanes"]}
record_script_check(fails, "a successful probe persists as definitive auth evidence (macOS keychain can't prove login)",
   s2["claude-code"]["auth"] == "ok")
os.environ["SPENDGUARD_ADVISOR_EXECUTOR"] = "claude-code"
res = {r["lane"]: r for r in lanes.probe()}
record_script_check(fails, "single-lane executor probes only its lane", res["codex"].get("skipped") and res["claude-code"]["ok"])

print("-- overage_nudge_line: fires ONLY when a KNOWN lane is at/below the display-warn level --")
from spendguard import config as _cfg


def _snap(rows, asof):
    _cfg.save_state(lanes._HEADROOM_SNAPSHOT, {"asof": asof, "rows": rows}, loud=False)


# a provider that exposes NO quota surface is 'unknown' (known=False) — never counted as 'low', no false nudge
_now = lanes.time.time()
_max_age_hours = _cfg._cfg_get("lanes", "headroom_max_usable_age_hours", lanes._HEADROOM_MAX_USABLE_AGE_HOURS_DEFAULT)
_max_age_seconds = _max_age_hours * lanes._HEADROOM_SECONDS_PER_HOUR
_reset = _now + _max_age_seconds
_exhausted = {"lane": "claude-code", "provider": "anthropic", "remaining_pct": 0,
              "buckets": [{"remaining_pct": 0, "reset_ts": _reset}], "known": True}
with patch.object(lanes, "time", private_module_time(lanes, time=Mock(return_value=_now))):
    _snap([{"lane": "codex", "provider": "openai", "remaining_pct": None, "buckets": None, "known": False}], _now)
    record_script_check(fails, "unknown-quota lane never nudges", lanes.overage_nudge_line(do_fetch=False) is None)
    # a KNOWN lane comfortably above the warn level → silent
    _remaining = lanes._QUOTA_WARN_PCT + 50
    _snap([{"lane": "claude-code", "provider": "anthropic", "remaining_pct": _remaining,
            "buckets": [{"remaining_pct": _remaining, "reset_ts": _reset}], "known": True}], _now)
    record_script_check(fails, "a lane above the warn level is silent", lanes.overage_nudge_line(do_fetch=False) is None)
    # a KNOWN lane at 0% (exhausted → overage) → a non-empty nudge string, and the low lane is named in it
    _snap([_exhausted], _now)
    _n = lanes.overage_nudge_line(do_fetch=False)
    record_script_check(fails, "an exhausted KNOWN lane produces a nudge string", isinstance(_n, str) and bool(_n.strip()))
    record_script_check(fails, "the nudge surfaces the low lane row it was given", _n is not None and "claude-code" in _n)
    _snap([_exhausted], _now - _max_age_seconds)
    record_script_check(fails, "an exhausted reading at the maximum age nudges",
                        bool(lanes.overage_nudge_line(do_fetch=False)))
    _snap([_exhausted], _now - _max_age_seconds - lanes._HEADROOM_SECONDS_PER_HOUR)
    record_script_check(fails, "an exhausted reading older than the maximum age is silent",
                        lanes.overage_nudge_line(do_fetch=False) is None)

del os.environ["SPENDGUARD_ADVISOR_EXECUTOR"]
print(f"\n{'[FAIL]' if fails else 'OK'} test_lanes: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
