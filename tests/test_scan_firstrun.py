"""`spendguard scan` — the zero-install first run (`uvx --from llm-spendguard spendguard scan`).

The old front door was pip install → install-hook → doctor → edit your script → run under the gated interpreter:
four steps and a venv mutation before any number appeared. And `report` — the obvious first command — does a live
provider-billing pull measured at OVER THREE MINUTES on a keyless install. A first impression that hangs is worse
than none.

Invariants pinned here (they are the promises printed on the command's first line):
  • NO network, NO LLM call, NO key required, and no writes outside SPENDGUARD_HOME;
  • the TWO AXES stay separate — est plan value is never summed into billed $, and the output says so;
  • empty machine → a helpful message, never a crash or a fake $0 headline;
  • it presents the EXISTING readers rather than re-implementing transcript parsing.
"""
import os, sys, tempfile
from unittest.mock import patch

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-scan-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

# Point the built-in transcript readers at EMPTY dirs under the temp home — this test asserts the COLD, empty-machine
# first run (scan.main([]) below), so the real ~/.claude corpus must not be ingested. Without this the cold-ledger
# scan re-parses the machine's gigabytes of transcripts and blows the suite's 120s budget (surfaced as a failure).
os.environ["SPENDGUARD_CC_DIR"] = os.path.join(os.environ["SPENDGUARD_HOME"], "projects")
os.environ["SPENDGUARD_CC_SESSIONS_DIR"] = os.path.join(os.environ["SPENDGUARD_HOME"], "sessions")
os.environ["SPENDGUARD_CODEX_DIR"] = os.path.join(os.environ["SPENDGUARD_HOME"], "codex")

from spendguard import scan

failures = 0
def check(label, cond):
    global failures
    ok = bool(cond)
    if not ok: failures += 1
    print(f"  [{'OK' if ok else 'FAIL'}] {label}")


FAKE = {
    "Claude Code": {"sessions": 12, "days": ["2026-07-01", "2026-07-09"], "total_usd": 1500.0,
                    "projects": {"lmm": 1000.0, "manga2anime": 500.0}, "models": {"claude-opus-4-8": 1500.0},
                    "error": None},
    "Codex": {"sessions": 0, "days": [], "total_usd": 0.0, "projects": {}, "models": {}, "error": None},
}

print("-- the two axes stay separate, and the output SAYS the value isn't billed --")
out = scan.render(FAKE)
check("est plan value is labelled as such", "EST PLAN VALUE" in out)
check("it states plainly this is NOT money billed", "NOT money billed" in out)
check("billed $ is shown as its own $0.00 line, not merged", "billed $ (plan-covered)" in out and "$0.00" in out)
check("totals the value axis correctly", "$1,500.00" in out)
check("per-project breakdown present", "lmm" in out and "manga2anime" in out)
check("a source with no data is reported honestly", "no transcripts found" in out)
check("no key/network is claimed anywhere in the header",
      "No keys, no network, nothing leaves this machine" in out)
check("it points at the NEXT step (gate a metered run)", "spendguard run --" in out)

print("-- an empty machine gets guidance, never a crash or a fake headline --")
from spendguard import sources as scan_sources
with patch.object(scan_sources, "discover_sources", return_value={"providers": [], "venvs": [], "ungated": []}) as discover_empty:
    empty = scan.render({"Claude Code": {"sessions": 0, "days": [], "total_usd": 0.0, "projects": {}, "models": {},
                                     "error": None},
                     "Codex": {"sessions": 0, "days": [], "total_usd": 0.0, "projects": {}, "models": {}, "error": None}})
check("empty scan invokes source discovery", discover_empty.call_count == 1)
check("says no transcripts were found", "No agent transcripts found" in empty)

check("no invented TOTAL on an empty machine", "TOTAL est value" not in empty)
check("offers the API path instead", "reconcile all" in empty)

print("-- an unreadable source degrades to a note, never an exception --")
broken = scan.render({"Claude Code": {"sessions": 0, "days": [], "total_usd": 0.0, "projects": {}, "models": {},
                                      "error": "permission denied"},
                      "Codex": FAKE["Codex"]})
check("the error is surfaced inline", "unreadable" in broken and "permission denied" in broken)

print("-- the '… N more' rollup accounts for every project (no money vanishes) --")
many = {"Claude Code": {"sessions": 1, "days": ["2026-07-01"], "total_usd": 55.0, "models": {},
                        "projects": {f"p{i}": float(i) for i in range(1, 11)}, "error": None},
        "Codex": FAKE["Codex"]}
o = scan.render(many)
check("overflow row present for >8 projects", "more" in o)
check("total still equals the sum of ALL projects ($55)", "$55.00" in o)

print("-- collect(): reads the EXISTING transcript readers, no re-implementation --")
from spendguard import sources as _srcmod

class _ThirdPartyTranscriptSource:
    NAME = "Third-party recorder"

    def read(self, days=None):
        return {"sessions": 1, "days": ["2026-07-09"], "total_usd": 2.0,
                "projects": {}, "models": {}}


with patch.object(_srcmod, "transcript_sources", return_value=(("third-party", _ThirdPartyTranscriptSource()),)):
    collected = scan.collect()
check("delegates to the transcript PORT (a registered third-party source appears without scan changes)",
      collected["Third-party recorder"]["sessions"] == 1)

_srcmod._register_builtins()
registered_names = {name for name, _factory in _srcmod._SOURCES.items()}
check("and the port registers the existing Claude Code and Codex readers",
      {"claude-code", "codex"} <= registered_names)

def _forbidden_scan_dependency(*args, **kwargs):
    raise AssertionError("scan crossed an offline/local-only dependency boundary")


with patch("glob.glob", side_effect=_forbidden_scan_dependency), \
        patch("socket.create_connection", side_effect=_forbidden_scan_dependency), \
        patch("urllib.request.urlopen", side_effect=_forbidden_scan_dependency), \
        patch("spendguard.adapters.call", side_effect=_forbidden_scan_dependency), \
        patch.object(_srcmod, "transcript_sources", return_value=()):
    isolated_collection = scan.collect()
check("scan does not glob transcripts, use network primitives, or call an LLM directly",
      isolated_collection == {})

print("-- it runs on a cold, empty home without a key and exits 0 --")
for var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
    os.environ.pop(var, None)
rc = scan.main([])
check("exit 0 with no keys and no config", rc == 0)
check("--days validates its argument", scan.main(["--days", "abc"]) == 2)

print("-- wired into the CLI as a first-class command --")
from _script_checks import cli_dispatch_preserves_owner_call
check("`spendguard scan` dispatches",
      cli_dispatch_preserves_owner_call("scan", "spendguard.scan:main", "rest"))

print(f"\n{'[FAIL]' if failures else 'OK'} test_scan_firstrun: {failures} failure(s)")
sys.exit(1 if failures else 0)
