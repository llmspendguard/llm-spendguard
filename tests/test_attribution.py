"""Shared classifier — iso_period buckets (incl the `ytd` regression), project_team_map, classify_items parse.
NO network: adapters.call + calls.context are stubbed. Isolated SPENDGUARD_HOME."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-attribution-")
import os, sys, tempfile, contextlib

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-test-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from _script_checks import record_script_check  # noqa: E402

from spendguard import attribution, adapters, calls

fails = []
# iso_period — the ytd branch was missing (fell through to month)
record_script_check(fails, "iso_period ytd", attribution.iso_period("2026-06-21", "ytd") == "2026-YTD")
record_script_check(fails, "iso_period quarter", attribution.iso_period("2026-06-21", "quarter") == "2026-Q2")
record_script_check(fails, "iso_period month", attribution.iso_period("2026-06-21", "month") == "2026-06")
record_script_check(fails, "iso_period week", attribution.iso_period("2026-06-21", "week").startswith("2026-W"))
record_script_check(fails, "iso_period day", attribution.iso_period("2026-06-21", "day") == "2026-06-21")
record_script_check(fails, "iso_period bad-day safe", attribution.iso_period("", "month") == "?")

# project_team_map
taxo = {"orgs": ["O"], "default_org": "Personal", "teams": [{"name": "t", "org": "O"}],
        "projects": [{"name": "P1", "org": "O", "team": "t"}]}
record_script_check(fails, "project_team_map", attribution.project_team_map(taxo).get("p1") == ("O", "t"))

# classify_items — stub the caged call + context (no spend, no corpus writes)
calls.context = lambda **k: contextlib.nullcontext()
adapters.call = lambda *a, **k: {"text": '{"items":[{"i":0,"org":"O","team":"t","project":"P1","confidence":90}]}',
                                 "cost": 0.0, "error": None}
res = attribution.classify_items([{"id": "x", "text": "build the P1 thing"}], taxo, run=True)
record_script_check(fails, "classify_items maps id→assignment", res.get("x", {}).get("project") == "P1")
record_script_check(fails, "classify_items confidence parsed (was dead 0)", res.get("x", {}).get("confidence") == 90)
record_script_check(fails, "classify_items estimate-only returns {}", attribution.classify_items([{"id": "y", "text": "z"}], taxo, run=False) == {})
record_script_check(fails, "classify_items skips empty text", attribution.classify_items([{"id": "z", "text": ""}], taxo, run=True) == {})

# tolerant parse: truncated/garbled JSON still recovers per-item
adapters.call = lambda *a, **k: {"text": 'noise {"items":[{"i":0,"org":"O","team":"t","project":"P2"}]} trailing',
                                 "cost": 0.0, "error": None}
record_script_check(fails, "classify_items tolerant parse", attribution.classify_items([{"id": "a", "text": "x"}], taxo, run=True).get("a", {}).get("project") == "P2")

# EVIDENCE SENT WHOLE: a long item (e.g. a codex session's first message, bounded at ~2000 upstream) must reach the
# classifier UNCUT. The old _prompt did (it.get('text'))[:240], dropping ~1770 chars — the org/team/project decision
# then ran on a 240-char head. Capture the prompt actually sent and assert the tail is present.
SENT = {}
def _capture_call(*a, **k):
    SENT["body"] = next((x for x in list(a) + list(k.values()) if isinstance(x, str) and "TAIL_MARKER" in x), "")
    return {"text": '{"items":[{"i":0,"org":"O","team":"t","project":"P1","confidence":80}]}', "cost": 0.0, "error": None}
adapters.call = _capture_call
LONG = "[repo:codex] " + ("alpha beta gamma " * 120) + " TAIL_MARKER_evidence_at_the_end"
assert len(LONG) > 1500
attribution.classify_items([{"id": "c", "text": LONG}], taxo, run=True)
record_script_check(fails, "classify_items sends the WHOLE item text (tail past the old 240 cut reaches the classifier)",
   "TAIL_MARKER_evidence_at_the_end" in SENT.get("body", ""))

print(("\n[FAIL] " if fails else "\n[OK] ") + f"attribution: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
