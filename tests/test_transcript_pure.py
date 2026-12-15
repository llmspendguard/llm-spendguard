"""conv.py + claudecode.py pure transforms — already separated from the file I/O (_scan_new_lines / _events_in do
the reads), but previously untested: project attribution from text/cwd, the cost-from-usage math (incl. cache
tokens), and the score-ranked dedup. Offline, isolated home. Script-style. (Module 3 of the decoupling follow-up.)"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-transcript-pure-")
import os, sys, tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-tpure-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from _script_checks import record_script_check
from spendguard import conv, claudecode, pricing

fails = []
# ── attribution is AGENTIC now: the regex keyword matcher conv._project_of/_PROJECT_RULES was REMOVED (it silently
#    mis-attributed real projects → 'unattributed'; see test_segment_attribution.py). Guard: it must not come back. ──
record_script_check(fails, "regex attribution removed (agentic-only): conv._project_of gone", not hasattr(conv, "_project_of"))
record_script_check(fails, "regex attribution removed: conv._PROJECT_RULES gone", not hasattr(conv, "_PROJECT_RULES"))

# ── conv._dedup_top: rank by _score (desc), drop near-identical text, cap at k ──
events = [
    {"text": "low signal note", "role": "assistant"},
    {"text": "the user said it cost $40", "role": "user", "costs": ["$40"], "runs": True},   # high score
    {"text": "the user said it cost $40", "role": "user", "costs": ["$40"], "runs": True},   # DUPLICATE text
    {"text": "a distinct medium event", "sigs": ["x"], "role": "user"},
]
top = conv._dedup_top(events, k=10)
texts = [e["text"] for e in top]
record_script_check(fails, "conv dedup: identical text collapses to one", texts.count("the user said it cost $40") == 1)
record_script_check(fails, "conv dedup: highest-score event ranks first", top[0]["text"] == "the user said it cost $40")
record_script_check(fails, "conv dedup: caps at k", len(conv._dedup_top(events, k=1)) == 1)

# ── claudecode._row_cost: $ from a usage dict. Returns (cost, in, out, cached) — the token split is HONEST:
#    in = new input + cache CREATION (display split), cached = cache READ (discounted). COST bills cache
#    creation via pricing's cache_creation_tok (1.25x base), not folded into in_tok at 1.0x. ──
u = {"input_tokens": 1000, "output_tokens": 500, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 100}
cost, tin, tout, tcached = claudecode._row_cost("claude-opus-4-8", u)
exp = pricing.realtime_cost("claude-opus-4-8", 1000 + 200, 500, 200, cache_creation_tok=100)
record_script_check(fails, "claudecode cost: matches pricing.realtime_cost with cache_creation billed at its own rate", abs(cost - exp) < 1e-12)
record_script_check(fails, "claudecode tokens: in = input + cache_creation (1100), cached = cache_read (200) — NOT lumped; out passthrough",
   tin == 1100 and tcached == 200 and tout == 500)
cost0, tin0, _, tcached0 = claudecode._row_cost("totally-unknown-model", u)
record_script_check(fails, "claudecode cost: unknown model → $0 (never crashes), tokens still split", cost0 == 0.0 and tin0 == 1100 and tcached0 == 200)

# ── claudecode._claudecode_project_of_cwd: cwd basename → project; empty → the 'claude-code' default ──
record_script_check(fails, "claudecode project: basename of cwd", claudecode._claudecode_project_of_cwd("/Users/me/Documents/lmm") == "lmm")
record_script_check(fails, "claudecode project: trailing slash handled", claudecode._claudecode_project_of_cwd("/Users/me/slide-recon/") == "slide-recon")
record_script_check(fails, "claudecode project: empty → 'claude-code'", claudecode._claudecode_project_of_cwd("") == "claude-code")

print(("\n[FAIL] " if fails else "\n[OK] ") + f"transcript_pure: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
