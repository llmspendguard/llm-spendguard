"""Offline PostToolUse size and cost notice contract."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-residency-gate-")
import os
import sys
import tempfile

os.environ["SPENDGUARD_NO_AUTOINSTALL"] = "1"
os.environ.pop("SPENDGUARD_HOOK_HOST", None)
os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-resgate-")
os.environ["SPENDGUARD_RESIDENCY_MIN_RESULT_BYTES"] = "100"
os.environ["SPENDGUARD_RESIDENCY_MIN_TURNS"] = "10"
os.environ["SPENDGUARD_RESIDENCY_MIN_RESIDENT_TOKENS"] = "1000"
os.environ["SPENDGUARD_RESIDENCY_REMAINING_TURNS_EST"] = "100"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard import residency_gate as rg, claudecode  # noqa: E402
from functools import partial
from unittest.mock import patch
from _script_checks import record_script_check

fails = []
ck = partial(record_script_check, fails)
claudecode.context_trajectory = lambda cid: {"turns": 50, "current": 500, "model": "claude-opus-4-8"}
big = {"tool_name": "Bash", "session_id": "S1", "tool_response": "Y" * 4000}

out = rg.evaluate_posttooluse(big)
message = out.get("systemMessage", "")
ck("large result in a long session reports size", message.startswith("spendguard residency: this Bash result added 3.9 KB"))
ck("message reports measured tokens", f"about {round(claudecode._toklen(big['tool_response']), -2):,} tokens" in message)
ck("message reports the configured cost horizon", "Keeping it costs " in message and "100 more turns." in message)
ck("same text reaches both hook channels", message == out.get("hookSpecificOutput", {}).get("additionalContext"))
ck("notice does not block", "permissionDecision" not in str(out) and out.get("hookSpecificOutput", {}).get("hookEventName") == "PostToolUse")
with patch.object(claudecode, "_cache_read_rate", return_value=None):
    ck("model without cache-read price reports size only",
       "Keeping it costs" not in rg.evaluate_posttooluse(big)["systemMessage"])
claudecode.context_trajectory = lambda cid: {"turns": 50, "current": 500}
ck("trajectory without model reports size only", "Keeping it costs" not in rg.evaluate_posttooluse(big)["systemMessage"])
claudecode.context_trajectory = lambda cid: {"turns": 50, "current": 500, "model": "claude-opus-4-8"}

ck("small result stays silent", rg.evaluate_posttooluse({**big, "tool_response": "ok"}) == {})
claudecode.context_trajectory = lambda cid: {"turns": 2, "current": 500, "model": "claude-opus-4-8"}
ck("early session stays silent", rg.evaluate_posttooluse(big) == {})
claudecode.context_trajectory = lambda cid: {"turns": 2, "current": 2000, "model": "claude-opus-4-8"}
ck("resident-context threshold can satisfy the long-session gate", bool(rg.evaluate_posttooluse(big).get("systemMessage")))
claudecode.context_trajectory = lambda cid: {"turns": 50, "current": 500, "model": "claude-opus-4-8"}

os.environ["SPENDGUARD_RESIDENCY_MIN_RESULT_BYTES"] = "5000"
ck("size threshold override changes gating", rg.evaluate_posttooluse(big) == {})
os.environ["SPENDGUARD_RESIDENCY_MIN_RESULT_BYTES"] = "100"
os.environ["SPENDGUARD_RESIDENCY_REMAINING_TURNS_EST"] = "2"
two_turn_notice = rg.evaluate_posttooluse(big).get("systemMessage", "")
os.environ["SPENDGUARD_RESIDENCY_REMAINING_TURNS_EST"] = "200"
two_hundred_turn_notice = rg.evaluate_posttooluse(big).get("systemMessage", "")
ck("remaining-turn override changes notice", "2 more turns." in two_turn_notice and "200 more turns." in two_hundred_turn_notice)
os.environ["SPENDGUARD_RESIDENCY_NUDGE"] = "0"
ck("kill switch is silent", rg.evaluate_posttooluse(big) == {})
os.environ["SPENDGUARD_RESIDENCY_NUDGE"] = "1"

original_trajectory = claudecode.context_trajectory
claudecode.context_trajectory = lambda cid: (_ for _ in ()).throw(OSError("synthetic unreadable transcript"))
ck("unreadable transcript fails open", rg.evaluate_posttooluse(big) == {})
claudecode.context_trajectory = original_trajectory
ck("malformed payload fails open", rg.evaluate_posttooluse({"tool_response": None}) == {})

print(f"\n{'[FAIL]' if fails else 'OK'} test_residency_gate: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
