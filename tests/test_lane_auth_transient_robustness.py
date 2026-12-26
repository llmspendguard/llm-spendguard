"""The codex lane must stay usable while its token is valid: a non-zero `codex login status` (the status subprocess
racing a concurrent token refresh) is NOT a logout — the token's own exp is authoritative — and a positive auth
retracts a stale 'logged out' banner. Without this, a valid 10-day token still produced hourly false re-login toasts
and phantom metered fallback. Offline: subprocess, exec and the token reader are monkeypatched; no codex CLI, no spend."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-auth-transient-robustness-")
import base64
import atexit
import json
import os
from unittest.mock import patch

from _private_module_time import private_module_time

import sys
import tempfile
import shutil
import time
from types import SimpleNamespace
from functools import partial
from _script_checks import scripted_process_results

LANE_AUTH_HOME_PREFIX = "sg-auth-robust-"
LANE_AUTH_RACE_PREFIX = "codex-authrace-"
LANE_AUTH_CODEX_HOME_PREFIX = "codex-home-"
LANE_AUTH_NEAR_EXPIRY_SECONDS = 30

def _lane_auth_owned_temp_dir(prefix):
    owned_path = tempfile.mkdtemp(prefix=prefix)
    atexit.register(shutil.rmtree, owned_path, ignore_errors=True)
    return owned_path


os.environ["SPENDGUARD_HOME"] = _lane_auth_owned_temp_dir(LANE_AUTH_HOME_PREFIX)
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
os.environ["OPENAI_API_KEY"] = "sk-test-auth-offline"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard import config  # noqa: E402
from spendguard import codex_exec, lanes, reliability  # noqa: E402

fails = []


def ck(name, ok):
    print(("  ok   " if ok else "  FAIL ") + name)
    return [] if ok else [name]


# --- (A) token-exp is authoritative: a non-zero status with a VALID token is NOT a logout ----------------------
with patch.dict(os.environ):
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    _orig_run, _orig_bin, _orig_time = codex_exec.subprocess.run, codex_exec._bin, codex_exec.time
    _orig_tok = codex_exec._token_unexpired
    codex_exec._bin = lambda: "/usr/bin/true"              # a resolvable exe so auth_status runs the (patched) subprocess
    codex_exec.time = private_module_time(
            codex_exec, sleep=lambda *_: None)  # don't actually wait the re-check backoff in a test
    try:
        run_ok, _ = scripted_process_results([SimpleNamespace(returncode=0, stdout="", stderr="")])
        codex_exec.subprocess.run = run_ok
        codex_exec._token_unexpired = lambda *a, **k: None   # a clean status never consults the token
        fails += ck("a clean status (rc 0) is authed with no token check", codex_exec.auth_status() == {"authed": True})

        run_valid, calls_v = scripted_process_results([
            SimpleNamespace(returncode=rc, stdout="", stderr="") for rc in [1, 1]])  # status always down...
        codex_exec.subprocess.run = run_valid
        codex_exec._token_unexpired = lambda *a, **k: True   # ...but the token on disk is VALID → authoritative
        fails += ck("a non-zero status with a VALID token is NOT a logout (the hourly false-toast fix)",
                    codex_exec.auth_status() == {"authed": True})
        fails += ck("...and it short-circuits BEFORE any re-check (one status call only)", calls_v["n"] == 1)

        run_exp, _ = scripted_process_results([
            SimpleNamespace(returncode=rc, stdout="", stderr="") for rc in [1, 1]])
        codex_exec.subprocess.run = run_exp
        codex_exec._token_unexpired = lambda *a, **k: False  # token genuinely expired → a real logout
        fails += ck("a non-zero status with an EXPIRED token is reported authed=False",
                    codex_exec.auth_status() == {"authed": False})

        run_transient, calls_t = scripted_process_results([
            SimpleNamespace(returncode=rc, stdout="", stderr="") for rc in [1, 0]])  # confirming re-check
        codex_exec.subprocess.run = run_transient
        codex_exec._token_unexpired = lambda *a, **k: None
        fails += ck("token unreadable + transient (1 then 0) recovers to authed via the re-check",
                    codex_exec.auth_status() == {"authed": True})
        fails += ck("...using exactly one confirming re-check (two status calls)", calls_t["n"] == 2)

        # token unreadable + status down on BOTH calls: the verdict now turns on whether auth.json is a refresh write in
        # flight (present-but-unreadable → inconclusive, NO toast) or a genuine logout (absent → False). This is the fix
        # for the recurring hourly banner — an unreadable token is never escalated to a confirmed logout.
        _ah = _lane_auth_owned_temp_dir(LANE_AUTH_RACE_PREFIX)
        _prev_ch = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = _ah
        try:
            codex_exec._token_unexpired = lambda *a, **k: None
            with open(os.path.join(_ah, "auth.json"), "w") as _fh:
                _fh.write("{}")                                  # auth.json PRESENT but token unreadable → mid-refresh write
            run_mid, _ = scripted_process_results([
                SimpleNamespace(returncode=rc, stdout="", stderr="") for rc in [1, 1]])
            codex_exec.subprocess.run = run_mid
            fails += ck("unreadable token + status down + auth.json PRESENT (mid-refresh) → None (inconclusive, no toast)",
                        codex_exec.auth_status() == {"authed": None})
            os.remove(os.path.join(_ah, "auth.json"))            # auth.json ABSENT → a real logout
            run_gone, _ = scripted_process_results([
                SimpleNamespace(returncode=rc, stdout="", stderr="") for rc in [1, 1]])
            codex_exec.subprocess.run = run_gone
            fails += ck("unreadable token + status down + auth.json ABSENT → authed False (a real logout still reports)",
                        codex_exec.auth_status() == {"authed": False})
        finally:
            if _prev_ch is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = _prev_ch
    finally:
        codex_exec.subprocess.run, codex_exec._bin, codex_exec.time = _orig_run, _orig_bin, _orig_time
        codex_exec._token_unexpired = _orig_tok



# --- (B) _token_unexpired decodes the JWT exp honestly (the authoritative signal itself) -----------------------
def _jwt(exp):
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).rstrip(b"=").decode()
    return "h." + payload + ".s"


_codex_home = _lane_auth_owned_temp_dir(LANE_AUTH_CODEX_HOME_PREFIX)
_orig_codex_home = os.environ.get("CODEX_HOME")
os.environ["CODEX_HOME"] = _codex_home
try:
    with open(os.path.join(_codex_home, "auth.json"), "w") as fh:
        json.dump({"tokens": {"access_token": _jwt(int(time.time()) + 10 * 86400)}}, fh)
    fails += ck("a token 10 days from exp reads unexpired (True)", codex_exec._token_unexpired() is True)

    with open(os.path.join(_codex_home, "auth.json"), "w") as fh:
        json.dump({"tokens": {"access_token": _jwt(int(time.time()) - 3600)}}, fh)
    fails += ck("a token past exp reads expired (False)", codex_exec._token_unexpired() is False)

    os.remove(os.path.join(_codex_home, "auth.json"))
    fails += ck("no auth.json reads inconclusive (None — never a false logout)", codex_exec._token_unexpired() is None)

    # NEAR-EXP (the refresh window): a token still VALID but within the expiry margin. With the default margin it reads
    # 'not unexpired' (False) — correct for 'safe to rely on for a long call' — but the LOGOUT decision must use
    # margin=0 (exp still in the future ⇒ logged in). This is the ~2min-before-refresh window that fired the hourly
    # 'codex lane LOGGED OUT' banner despite a valid token.
    _near_exp_now = int(time.time())
    with open(os.path.join(_codex_home, "auth.json"), "w") as fh:
        json.dump({"tokens": {"access_token": _jwt(_near_exp_now + LANE_AUTH_NEAR_EXPIRY_SECONDS)}}, fh)
    with patch.object(codex_exec, "_token_unexpired", partial(codex_exec._token_unexpired, now=_near_exp_now)):
        fails += ck("near-exp token: default margin reports False (not safe to rely on for a long call)",
                    codex_exec._token_unexpired() is False)
        fails += ck("near-exp token: margin=0 reports True (exp still in the future ⇒ LOGGED IN)",
                    codex_exec._token_unexpired(margin=0) is True)
        # End-to-end, a flaky status plus a valid near-expiry token must not show a logout.
        _sr, _sb = codex_exec.subprocess.run, codex_exec._bin
        codex_exec._bin = lambda: "/usr/bin/true"
        codex_exec.subprocess.run = (lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=""))
        try:
            with patch.dict(os.environ):
                os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
                fails += ck("auth_status: non-zero status + near-exp valid token → authed True (the screenshot banner is gone)",
                        codex_exec.auth_status() == {"authed": True})
        finally:
            codex_exec.subprocess.run, codex_exec._bin = _sr, _sb
finally:
    if _orig_codex_home is None:
        os.environ.pop("CODEX_HOME", None)
    else:
        os.environ["CODEX_HOME"] = _orig_codex_home


# --- (C) a positive auth retracts a stale 'logged out' banner (self-heal, no served call needed) ---------------
reliability.note_lane_auth_down("codex", "codex login")      # seed the persistent event-auth down row
_row = reliability._health_db().execute(
    "SELECT reachable, source FROM lane_health WHERE resource='codex'").fetchone()
fails += ck("precondition: codex banner is down (reachable=0, event-auth)", _row and _row[0] == 0 and _row[1] == "event-auth")

_orig_auth = codex_exec.auth_status
codex_exec.auth_status = lambda *a, **k: {"authed": True}     # the lane's exec now reports logged-in
try:
    out = lanes.lane_auth_status("codex", ttl=0)             # ttl=0 bypasses the brief status cache
    fails += ck("lane_auth_status reports authed=True", out.get("authed") is True)
    _row2 = reliability._health_db().execute(
        "SELECT reachable, source FROM lane_health WHERE resource='codex'").fetchone()
    fails += ck("the stale banner self-healed on positive auth (reachable=1, event-recovered)",
                _row2 and _row2[0] == 1 and _row2[1] == "event-recovered")
finally:
    codex_exec.auth_status = _orig_auth

print(("\n[FAIL] " if fails else "\nOK ") + "lane_auth_transient_robustness: %d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
