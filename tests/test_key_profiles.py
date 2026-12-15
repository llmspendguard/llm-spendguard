"""Key PROFILES + key FINGERPRINT — per-repo key selection and per-key spend attribution.

Profiles: one global keys.env holds every workspace/project-scoped key as `<VAR>__<profile>` entries;
a repo's `key_profile` (or $SPENDGUARD_KEY_PROFILE) selects them. Precedence: real env → profile entry
→ unsuffixed entry; suffixed entries NEVER leak without their profile. Fingerprint: budget.record_charge
stamps sha256[:8]:last4 of the env-resolved provider key on every charge (local-only); by_key rolls up
$ per (provider, key); reconcile/true-down marker rows carry no key. Offline, zero network.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-key-profiles-")
import os, sys, tempfile
if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-keys-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

# Seed keys.env into the ACTIVE isolated home BEFORE spendguard imports (load_key_files runs at config
# import). Outside the re-exec block on purpose: the pytest runner pre-sets SPENDGUARD_TEST_ISOLATED
# with its own home, so the block above is skipped there and seeding must happen either way.
LMM_ANTHROPIC_FIXTURE_KEY = "sk-lmm-ant-2222"
# Published known answer for the LMM Anthropic fixture key.
EXPECTED_LMM_ANTHROPIC_KEY_FINGERPRINT = "ce9b7c05:2222"
SECOND_ANTHROPIC_FIXTURE_KEY = "sk-second-key-9999"
# Published known answer for the second Anthropic fixture key.
EXPECTED_SECOND_ANTHROPIC_KEY_FINGERPRINT = "f7dbb051:9999"
_home = os.environ["SPENDGUARD_HOME"]
os.makedirs(_home, exist_ok=True)
open(os.path.join(_home, "keys.env"), "w").write(
    "OPENAI_API_KEY=sk-base-oai-0001\n"
    "OPENAI_API_KEY__lmm=sk-lmm-oai-1111\n"
    f"ANTHROPIC_API_KEY__lmm={LMM_ANTHROPIC_FIXTURE_KEY}\n"
    "GEMINI_API_KEY=g-base-3333\n"
)
for _v in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
    os.environ.pop(_v, None)      # a leaked real/runner env key must not shadow the seeded file

import subprocess
from _script_checks import record_script_check
from spendguard import config, budget
from spendguard.store.configuration import provider_keys

fails = []


def reset_keys(profile=None, real_env=None):
    """Re-run the import-time loader under a chosen profile / pre-set real env."""
    for var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "SPENDGUARD_KEY_PROFILE"):
        os.environ.pop(var, None)
    provider_keys._KEYS_SET_BY_SPENDGUARD.clear()
    if profile:
        os.environ["SPENDGUARD_KEY_PROFILE"] = profile
    for k, v in (real_env or {}).items():
        os.environ[k] = v
    config.load_key_files()


print("-- no profile: unsuffixed entries load; suffixed entries NEVER leak --")
reset_keys()
record_script_check(fails, "base key loads", os.environ.get("OPENAI_API_KEY") == "sk-base-oai-0001")
record_script_check(fails, "suffixed entry does not leak without its profile", "ANTHROPIC_API_KEY" not in os.environ)

print("-- profile active: profile entries override file base; base stands where no profile entry exists --")
reset_keys(profile="lmm")
record_script_check(fails, "profile overrides the unsuffixed file entry", os.environ.get("OPENAI_API_KEY") == "sk-lmm-oai-1111")
record_script_check(fails, "profile supplies vars the base lacks", os.environ.get("ANTHROPIC_API_KEY") == LMM_ANTHROPIC_FIXTURE_KEY)
record_script_check(fails, "vars with no profile entry keep the base value", os.environ.get("GEMINI_API_KEY") == "g-base-3333")

print("-- a REAL environment variable always wins, even over the profile --")
reset_keys(profile="lmm", real_env={"OPENAI_API_KEY": "sk-real-from-ci"})
record_script_check(fails, "real env beats the profile entry", os.environ.get("OPENAI_API_KEY") == "sk-real-from-ci")
record_script_check(fails, "profile still fills the vars real env didn't set", os.environ.get("ANTHROPIC_API_KEY") == LMM_ANTHROPIC_FIXTURE_KEY)

print("-- key fingerprint: sha256[:8]:last4 of the serving key; '' when unknown --")
reset_keys(profile="lmm")
key = os.environ["ANTHROPIC_API_KEY"]
want = EXPECTED_LMM_ANTHROPIC_KEY_FINGERPRINT
record_script_check(fails, "fingerprint shape + value", config.key_fingerprint("anthropic") == want)
record_script_check(fails, "unknown provider → ''", config.key_fingerprint("vast.ai") == "")
os.environ.pop("ANTHROPIC_API_KEY")
record_script_check(fails, "no key set → ''", config.key_fingerprint("anthropic") == "")
os.environ["ANTHROPIC_API_KEY"] = key

print("-- charges stamp the key; by_key rolls up per (provider, key); marker rows carry none --")
budget.record_charge("anthropic", "claude-haiku-4-5", "batch", 12.5, project="lmm")
budget.record_charge("anthropic", "claude-haiku-4-5", "realtime", 2.5, project="lmm")
os.environ["ANTHROPIC_API_KEY"] = SECOND_ANTHROPIC_FIXTURE_KEY      # a second key serves the next call
budget.record_charge("anthropic", "claude-opus-4-8", "batch", 5.0, project="healiom")
budget.record_reconciled("2026-06-03", "anthropic", 7.0, project="lmm")           # mirror row: no key
budget.record_true_down("2026-06-03", "anthropic", "claude-haiku-4-5", 1.0, "lmm")  # correction row: no key
bk = budget.by_key()
fp2 = EXPECTED_SECOND_ANTHROPIC_KEY_FINGERPRINT
record_script_check(fails, "first key carries batch+realtime ($15)", abs(bk[("anthropic", want)]["cost"] - 15.0) < 1e-6
   and bk[("anthropic", want)]["calls"] == 2)
record_script_check(fails, "second key attributed separately ($5)", abs(bk[("anthropic", fp2)]["cost"] - 5.0) < 1e-6)
record_script_check(fails, "reconcile/true-down marker rows excluded from the per-key view",
   ("anthropic", "(none)") not in bk)
_krow = next((r for r in budget._ledger().query(where={"model": "claude-opus-4-8"})
              if r.get("batch_usd") not in (None, "")), None)
record_script_check(fails, "the stamped fp is the key at RECORD time (not a cached stale one)", _krow and _krow["key_fp"] == fp2)

print("-- keys CLI runs offline and never prints the serving key --")
_keys_cli = subprocess.run([sys.executable, "-m", "spendguard", "keys"], capture_output=True, text=True)
record_script_check(fails, "keys command succeeds", _keys_cli.returncode == 0)
record_script_check(fails, "keys command shows fingerprint without secret", fp2 in _keys_cli.stdout
                    and os.environ["ANTHROPIC_API_KEY"] not in _keys_cli.stdout)

print("-- schema: the new knobs are documented --")
from spendguard import config_schema
s = {(o["section"], o["key"]): o for o in config_schema.SETTINGS}
record_script_check(fails, "keys.key_profile documented", ("keys", "key_profile") in s
   and s[("keys", "key_profile")]["env"] == "SPENDGUARD_KEY_PROFILE")
record_script_check(fails, "advisor.pool_cooldown_s documented", ("advisor", "pool_cooldown_s") in s)
record_script_check(fails, "advisor.executor enum covers codex + pool",
   "codex" in s[("advisor", "executor")]["kind"] and "pool" in s[("advisor", "executor")]["kind"])

print(f"\n{'[FAIL]' if fails else 'OK'} test_key_profiles: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
