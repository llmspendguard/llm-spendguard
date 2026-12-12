"""Executor POOL routing (adapters._lane_for + call) — N subscriptions at once, provider-respecting:
`pool` serves anthropic-model prompts on the claude-code lane AND openai-model prompts on the codex
lane, NEVER cross-provider (the recorded model must be the model that answered). A lane failure cools
that lane (advisor.pool_cooldown_s) so bursts go straight to the API; single-lane settings only ever
touch their own provider. Offline: both lane modules stubbed, no CLI, no network.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-executor-pool-")
import os, sys, tempfile
from unittest.mock import patch
os.environ.setdefault("OPENAI_API_KEY", "sk-test-offline")          # offline: key RESOLUTION must succeed (lanes + the
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-test-offline")   #   metered fallback are stubbed; test_runner's dead
#   proxy fails any real call in ms) — a fake key never bills (its "a test that needs a key sets its own fake one" rule)
if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-pool-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

# This test isolates provider-respecting executor-pool routing. The dedicated quota-preflight acceptance script
# covers the default-on Anthropic avoidance policy and its authorization behavior.
os.environ["SPENDGUARD_AVOID_CLAUDE_LANE"] = "off"

from _script_checks import record_script_check
from spendguard import adapters, subscription_exec, codex_exec, resource_state, config
import openai
import anthropic

# The API path must fail deterministically without contacting a provider.  In particular,
# a dead proxy is not a test double: inherited proxy bypass settings and host networking
# change its result and latency.  Keep the real recovery ladder and gate in the test.
def reject_executor_pool_network(*_args, **_kwargs):
    raise RuntimeError("executor-pool test metered transport unavailable")

openai.OpenAI = reject_executor_pool_network
anthropic.Anthropic = reject_executor_pool_network
os.environ["SPENDGUARD_LANE_BACKOFF_S"] = "0"
os.environ["SPENDGUARD_LANE_QUEUE_DEADLINE_S"] = "0"

fails = []


calls_made = {"claude": 0, "codex": 0}


def claude_ok(prompt, system=None, model=None, timeout=None, **_kw):
    calls_made["claude"] += 1
    return {"text": "CLAUDE LANE", "in_tok": 10, "out_tok": 5, "latency": 0.1, "error": None}


def codex_ok(prompt, system=None, model=None, timeout=None, **_kw):
    calls_made["codex"] += 1
    return {"text": "CODEX LANE", "in_tok": 11, "out_tok": 6, "latency": 0.1, "error": None}


subscription_exec.run_prompt = claude_ok
codex_exec.run_prompt = codex_ok
os.environ["SPENDGUARD_ADVISOR_EXECUTOR"] = "pool"
os.environ["SPENDGUARD_POOL_COOLDOWN_S"] = "3600"

print("-- pool: each provider's prompts ride its OWN plan lane --")
r = adapters.call("claude-haiku-4-5-20251001", "classify…", sig="test:executor-pool")
record_script_check(fails, "anthropic model → claude-code lane, $0 billed",
   r.get("executor") == "claude-code" and r["text"] == "CLAUDE LANE" and r["cost"] == 0.0)
r = adapters.call("openai:gpt-5.5", "classify…", sig="test:executor-pool")
record_script_check(fails, "openai model → codex lane, $0 billed",
   r.get("executor") == "codex" and r["text"] == "CODEX LANE" and r["cost"] == 0.0)
record_script_check(fails, "no cross-lane leakage", calls_made == {"claude": 1, "codex": 1})

print("-- lane failure → cooldown → straight to API until it expires --")
def codex_down(prompt, system=None, model=None, timeout=None, **_kw):
    calls_made["codex"] += 1
    return {"error": "plan window exhausted"}
codex_exec.run_prompt = codex_down
with patch.dict(os.environ):
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    r = adapters.call("openai:gpt-5.5", "classify…", sig="test:executor-pool", allow_metered_fallback=True)
record_script_check(fails, "failed lane falls back to the API path (its error, not the lane's; tagged executor='api')",
   r.get("executor") == "api" and r.get("error") and "plan window" not in (r.get("error") or ""))
n = calls_made["codex"]
with patch.dict(os.environ):
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    r2 = adapters.call("openai:gpt-5.5", "classify…", sig="test:executor-pool", allow_metered_fallback=True)
record_script_check(fails, "cooling lane still confirms recovery before a paid fallback",
   calls_made["codex"] > n and r2.get("executor") == "api"
   and any(e["rung"] == "metered_authorized" for e in r2.get("lane_recovery", [])))
record_script_check(fails, "the OTHER lane is unaffected by the cooldown",
   adapters.call("claude-haiku-4-5-20251001", "x", sig="test:executor-pool").get("executor") == "claude-code")
resource_state._reset()
codex_exec.run_prompt = codex_ok
record_script_check(fails, "after cooldown clears the lane serves again",
   adapters.call("openai:gpt-5.5", "x", sig="test:executor-pool").get("executor") == "codex")

print("-- single-lane settings never touch the other provider --")
os.environ["SPENDGUARD_ADVISOR_EXECUTOR"] = "claude-code"
n = calls_made["codex"]
r = adapters.call("openai:gpt-5.5", "x", sig="test:executor-pool")
record_script_check(fails, "executor=claude-code + openai model → API (codex lane never called), tagged executor='api'",
   calls_made["codex"] == n and r.get("executor") == "api")
os.environ["SPENDGUARD_ADVISOR_EXECUTOR"] = "codex"
n = calls_made["claude"]
r = adapters.call("claude-haiku-4-5-20251001", "x", sig="test:executor-pool")
record_script_check(fails, "executor=codex + anthropic model → API (claude lane never called), tagged executor='api'",
   calls_made["claude"] == n and r.get("executor") == "api")
os.environ["SPENDGUARD_ADVISOR_EXECUTOR"] = "api"
n = dict(calls_made)
adapters.call("claude-haiku-4-5-20251001", "x", sig="test:executor-pool"); adapters.call("openai:gpt-5.5", "x", sig="test:executor-pool")
record_script_check(fails, "executor=api touches no lane at all", calls_made == n)

print("-- subscription rows recorded per lane (billed axis honest at $0) --")
from spendguard import calls as callstore
rows = [r for r in (callstore.recent(20) or []) if r.get("kind") == "subscription"] if hasattr(callstore, "recent") else None
if rows is None:
    print("  (calls.recent not available — recording covered by test_subscription_exec)")
else:
    record_script_check(fails, "subscription rows exist for both providers",
       {r.get("provider") for r in rows} >= {"anthropic", "openai"})

print(f"\n{'[FAIL]' if fails else 'OK'} test_executor_pool: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
