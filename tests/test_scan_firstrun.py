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

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-scan-firstrun-")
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
out_lines = out.splitlines()
check("est plan value is labelled as such", "  EST PLAN VALUE — what this work would cost at API rates." in out_lines)
check("it states plainly this is NOT money billed", "  This is NOT money billed: it is plan-covered usage, and it is never added to your actual $." in out_lines)
check("billed $ is shown as its own $0.00 line, not merged", f"    {'billed $ (plan-covered)':<34}{'$0.00':>12}" in out_lines)
check("totals the value axis correctly", f"    {'TOTAL est value':<34}{'$1,500.00':>12}" in out_lines)
check("per-project breakdown present", all(f"    {name:<34}{amount:>12}" in out_lines for name, amount in (("lmm", "$1,000.00"), ("manga2anime", "$500.00"))))
check("a source with no data is reported honestly", f"  {'Codex':<13} no transcripts found" in out_lines)
check("no key/network is claimed anywhere in the header",
      "spendguard scan — local coding-agent usage. No keys, no network, nothing leaves this machine." in out_lines)
check("it points at the NEXT step (gate a metered run)", "    spendguard run -- python your_job.py   # gate a METERED run: caps + a cost estimate before submit" in out_lines)

print("-- an empty machine gets guidance, never a crash or a fake headline --")
from spendguard import sources as scan_sources
with patch.object(scan_sources, "discover_sources", return_value={"providers": [], "venvs": [], "ungated": []}) as discover_empty:
    empty = scan.render({"Claude Code": {"sessions": 0, "days": [], "total_usd": 0.0, "projects": {}, "models": {},
                                     "error": None},
                     "Codex": {"sessions": 0, "days": [], "total_usd": 0.0, "projects": {}, "models": {}, "error": None}})
check("empty scan invokes source discovery", discover_empty.call_count == 1)
check("says no transcripts were found", "  No agent transcripts found (Claude Code / Codex are built in; other tools plug in via" in empty.splitlines())

check("no invented TOTAL on an empty machine", empty.splitlines() == [
    "spendguard scan — local coding-agent usage. No keys, no network, nothing leaves this machine.", "",
    f"  {'Claude Code':<13} no transcripts found", f"  {'Codex':<13} no transcripts found", "",
    "  No agent transcripts found (Claude Code / Codex are built in; other tools plug in via",
    "  the `spendguard.providers` entry point). Here's what this machine can spend through anyway:", "",
    "    providers with a key : (none — add one to keys.env)", "    venvs that can spend : 0 (0 NOT gated)", "",
    "  Next:", "    add a provider key to ~/.spendguard/keys.env, then `spendguard reconcile all`",
    "    spendguard sources                     # the full picture"])
check("offers the API path instead", "    add a provider key to ~/.spendguard/keys.env, then `spendguard reconcile all`" in empty.splitlines())

print("-- an unreadable source degrades to a note, never an exception --")
broken = scan.render({"Claude Code": {"sessions": 0, "days": [], "total_usd": 0.0, "projects": {}, "models": {},
                                      "error": "permission denied"},
                      "Codex": FAKE["Codex"]})
check("the error is surfaced inline", f"  {'Claude Code':<13} (unreadable: permission denied)" in broken.splitlines())

print("-- the '… N more' rollup accounts for every project (no money vanishes) --")
many = {"Claude Code": {"sessions": 1, "days": ["2026-07-01"], "total_usd": 55.0, "models": {},
                        "projects": {f"p{i}": float(i) for i in range(1, 11)}, "error": None},
        "Codex": FAKE["Codex"]}
o = scan.render(many)
check("overflow row present for >8 projects", f"    {'… 2 more':<34}{'$3.00':>12}" in o.splitlines())
check("total still equals the sum of ALL projects ($55)", f"    {'TOTAL est value':<34}{'$55.00':>12}" in o.splitlines())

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

from spendguard.generate.spend_capture import claudecode as scan_claude_reader, codex as scan_codex_reader
for source_key, reader, writer in (("claude-code", scan_claude_reader, "_save_claudecode_state"),
                                   ("codex", scan_codex_reader, "_save_state")):
    reader_state = {"sessions": {"test-session": {}}, "ledger": {}}
    with patch.object(reader, "update", return_value=(reader_state, None)) as reader_update, \
            patch.object(reader, writer) as reader_save:
        reader_result = _srcmod._SOURCES[source_key]().read()
    check(f"{source_key} factory delegates to its existing reader and persists its state",
          reader_update.call_count == 1 and reader_save.call_args.args == (reader_state,)
          and reader_result["sessions"] == len(reader_state["sessions"]))

forbidden_scan_attempts = []

def _forbidden_scan_dependency(*args, **kwargs):
    forbidden_scan_attempts.append((args, kwargs))
    raise AssertionError("scan crossed an offline/local-only dependency boundary")


with patch("glob.glob", side_effect=_forbidden_scan_dependency), \
        patch("socket.create_connection", side_effect=_forbidden_scan_dependency), \
        patch("urllib.request.urlopen", side_effect=_forbidden_scan_dependency), \
        patch("spendguard.adapters.call", side_effect=_forbidden_scan_dependency), \
        patch.object(_srcmod, "transcript_sources", return_value=()):
    isolated_collection = scan.collect()
check("scan does not glob transcripts, use network primitives, or call an LLM directly",
      isolated_collection == {} and not forbidden_scan_attempts)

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
