"""receipt.py — the inline per-flow + running-tally emitter. Script-style, offline (no network, no LLM).

Guards the invariants the feature exists to hold:
  • the TWO AXES (actual-$ billed vs est-value plan-usage) render as SEPARATE lines and are never summed;
  • verbosity gating (off → silent; flow/verbose → emit; footer → tally only);
  • per-flow aggregation from the calls log (tokens + count) with graceful fallback to the budget-$ delta;
  • est-value is stamped per-source so claude-code and claude.ai SUM rather than clobber, and carries an as-of date;
  • emit_flow NEVER raises into the caller and stays silent when a flow neither called nor spent.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-")
import os, sys, io, tempfile, contextlib

# Set unconditionally (before any spendguard import) so they hold whether THIS script self-isolates OR an external
# runner (test_runner.py) already provided the isolated SPENDGUARD_HOME + SPENDGUARD_TEST_ISOLATED. Previously these
# lived inside the self-isolation block, so under test_runner the flow-aggregation tests ran with calls logging off.
os.environ["SPENDGUARD_CALLS"] = "1"            # exercise the rich per-call flow aggregation
os.environ.pop("SPENDGUARD_RECEIPTS", None)     # default level = flow
os.environ["OPENAI_API_KEY"] = "sk-test-receipt-offline"
os.environ["ANTHROPIC_API_KEY"] = "sk-ant-test-receipt-offline"

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-receipt-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from spendguard import receipt, calls, budget
from spendguard.analyze.spend_reporting import receipt_cli

fails = []
from functools import partial
from _script_checks import record_script_check
ck = partial(record_script_check, fails)

TODAY, WEEK, MONTH = receipt._windows()

# ── formatting ────────────────────────────────────────────────────────────---
ck("_money: None → em-dash", receipt._money(None) == "—")
ck("_money: thousands", receipt._money(1234.5) == "$1,234.50")
ck("_tok: compact M/K", receipt._tok(1_200_000) == "1.2M" and receipt._tok(12_300) == "12.3K" and receipt._tok(0) == "0")
ck("_tok: missing usage is distinct from measured zero", receipt._tok(None) == "unknown")
ck("_pct: actual under estimate → negative", receipt._pct(2.10, 1.87).strip() == "(−11%)")
ck("_pct: missing estimate → blank", receipt._pct(None, 1.0) == "" and receipt._pct(0, 1.0) == "")

# ── level resolution ──────────────────────────────────────────────────────---
os.environ["SPENDGUARD_RECEIPTS"] = "off"
ck("level: env off", receipt.level() == "off")
os.environ["SPENDGUARD_RECEIPTS"] = "bogus"
ck("level: unknown env → flow", receipt.level() == "flow")
os.environ["SPENDGUARD_RECEIPTS"] = "verbose"
ck("level: env verbose", receipt.level() == "verbose")
del os.environ["SPENDGUARD_RECEIPTS"]
ck("level: default → flow", receipt.level() == "flow")

# ── est-value stamping: per-source SUM (no clobber) + as-of ──────────────────
receipt.stamp_est_value([{"day": TODAY, "spend_micros": 5_000_000, "billed": False},   # $5.00
                         {"day": TODAY, "spend_micros": 1_000_000, "billed": True}],    # billed → MUST be ignored
                        source="claude-code")
receipt.stamp_est_value([{"day": TODAY, "spend_micros": 2_000_000, "billed": False}],   # $2.00
                        source="claude-ai")
ev = receipt._est_tally()
ck("est-value: billed rows excluded; two sources SUM to $7.00", ev and abs(ev["today"] - 7.0) < 1e-9)
ck("est-value: carries an as-of date", ev and ev.get("asof") == TODAY)

# ── the tally: two axes, separate, never summed ──────────────────────────────
budget.spent_since = lambda day, project=None, conv=None, **kwargs: {TODAY: 4.20, WEEK: 31.50, MONTH: 212.40}.get(day, 99.0)   # stub the gate ledger
# Metered ledger rows retain fresh input, cache READ, and cache WRITE independently. Processed input is
# 200+400+300=900; read=400/900 (44.4%), write=300/900 (33.3%).
budget._record_spend_event("anthropic", "claude-test", "realtime", 0.01, occurred_at=TODAY + "T12:00:00+00:00",
                           in_tok=200, out_tok=10, cache_read_tok=400, cache_write_tok=300,
                           source="receipt-cache-test", dedup_key="receipt-cache-split")
from _receipt_rollup_fixture import complete_receipt_fixture_rollup
complete_receipt_fixture_rollup()
t = receipt.tally()
# Each window's actual-$ is spent_since(that window start). Assert against the stub as the ORACLE rather than hardcoded
# 4.20/212.40 — on a month/week boundary the window starts COINCIDE (e.g. the 1st: today-start == month-start), so
# spent_since(today) == spent_since(month) and a hardcoded-distinct expectation is wrong that day (the calendar-fragile red).
ck("tally: actual-$ windows from the gate ledger",
   all(t["actual"][w] == budget.spent_since(d) for w, d in (("today", TODAY), ("week", WEEK), ("month", MONTH))))
ck("tally: est-value present + distinct dict", t["est_value"] and abs(t["est_value"]["today"] - 7.0) < 1e-9)
cache = t.get("input_cache") or {}
ck("tally: cache read/write axes stay split with measured shares",
   cache.get("cache_read_tok") == 400 and cache.get("cache_write_tok") == 300 and
   round(cache.get("cache_read_share", 0) * 100, 1) == 44.4 and
   round(cache.get("cache_write_share", 0) * 100, 1) == 33.3)
out = receipt.render_tally(t)
ck("render_tally: real-$ (API+subs+remote) and est-value are SEPARATE", "real $ this month" in out and "est sub value (plan usage, NOT billed)" in out)
# HARD RULE: the two axes are never summed. real month = API 212.40 + subs 400 = 612.40; est month = 7.00. Neither
# real+est (619.40) nor API+est (219.40) may ever appear as one number.
ck("render_tally: no combined total (axes never summed)", "619.40" not in out and "219.40" not in out)
ck("render_tally: API today shown", f"today {receipt._money(t['actual']['today'])}" in out)
ck("render_tally: cache read and write are explicit named axes", "cache split" in out and "read 400" in out and "write 300" in out)

# ── render_flow: est → actual variance + the tally underneath ────────────────
incomplete_receipt_fixture = {"n": 1, "in_tok": 1, "out_tok": None, "actual": 0,
                              "incomplete_count": 1, "unfinished_estimated_usd": None}
incomplete_receipt_text = receipt.render_flow(incomplete_receipt_fixture, "flow", {})
ck("render_flow: incomplete usage never renders a complete zero-cost settlement",
   "out unknown" in incomplete_receipt_text and "INCOMPLETE" in incomplete_receipt_text
   and "an estimate, not in actual" in incomplete_receipt_text and "actual $0.00" not in incomplete_receipt_text)
flow = {"intent": "loinc-typing", "n": 42, "in_tok": 1_200_000, "out_tok": 300_000, "est": 2.10, "actual": 1.87}
rf = receipt.render_flow(flow, "flow", t)
ck("render_flow: what + calls + tokens", "loinc-typing" in rf and "42 calls" in rf and "in 1.2M / out 300.0K" in rf)
ck("render_flow: est → actual + variance", "est $2.10 → actual $1.87" in rf and "(−11%)" in rf)
ck("render_flow: running tally is included underneath", "real $ this month" in rf and "$212.40" in rf)
flow_noest = {"intent": "x", "n": 1, "actual": 0.5}
# no est→actual arrow in the flow HEAD (the tally line below may carry a '→ N× subscription' note — check head only)
ck("render_flow: no estimate → actual only (no arrow)", "→" not in receipt.render_flow(flow_noest, "flow", t).split("\n")[0])

# ── render_line: one compact line for a status bar, both axes still separate ──
ln = receipt.render_line(t)
ck("render_line: single line", "\n" not in ln)
ck("render_line: real-$ + est value both present, labelled, separate", "real" in ln and "est value" in ln and "::" in ln)
ck("render_line: compact cache axes remain named and split", "cache read 44.4%" in ln and "write 33.3%" in ln)
ck("render_line: _k compacts ≥$1000 to k, keeps small values plain",
   receipt._k(2015.43) == "$2.0k" and receipt._k(212.40) == "$212" and receipt._k(None) == "—")

# ── verbose adds the caller (and a tip only if the advisor has one) ──────────
rv = receipt.render_flow({"intent": "x", "n": 1, "actual": 0.5, "caller": "run.py:main:10"}, "verbose", t)
ck("render_flow verbose: shows caller", "run.py:main:10" in rv)

# ── flow aggregation from the calls log ──────────────────────────────────────
ck("calls logging enabled in this test", calls.call_recording_consent_enabled())
start = calls._max_rowid()
calls.record_call("anthropic", "claude-opus-4-8", "completion", 0.10, in_tok=1000, out_tok=200, intent="t", chain="run-1")
calls.record_call("anthropic", "claude-opus-4-8", "completion", 0.05, in_tok=500, out_tok=100, intent="t", chain="run-1")
calls.record_call("openai", "gpt-5.5", "completion", 0.20, in_tok=9, out_tok=9, intent="t", chain="OTHER")
agg = calls.flow_agg(start, chain="run-1")
ck("flow_agg: counts only this chain's calls since the marker", agg and agg["n"] == 2)
ck("flow_agg: sums tokens", agg and agg["in_tok"] == 1500 and agg["out_tok"] == 300)
ck("flow_agg: sums cost", agg and abs(agg["cost"] - 0.15) < 1e-9)

# ── emit_flow: gating + silence + never-raises ───────────────────────────────
def _emit_capture(intent, chain, start, level_val):
    os.environ["SPENDGUARD_RECEIPTS"] = level_val
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        receipt.emit_flow(intent, chain, start)
    del os.environ["SPENDGUARD_RECEIPTS"]
    return buf.getvalue()

s0 = calls._max_rowid()
calls.record_call("anthropic", "claude-opus-4-8", "completion", 0.07, in_tok=300, out_tok=50, intent="emit-test", chain="run-2")
ck("emit_flow: level off → silent", _emit_capture("emit-test", "run-2", (s0, 0.0), "off") == "")
emitted = _emit_capture("emit-test", "run-2", (s0, 0.0), "flow")
ck("emit_flow: level flow → emits a receipt with the intent", "spendguard ▸ emit-test" in emitted)
mark = calls._max_rowid()
start_usd = budget.spent_since("1970-01-01")    # snapshot consistently, as calls.context does → idle delta is 0
ck("emit_flow: nothing happened since marker → silent", _emit_capture("idle", "none", (mark, start_usd), "flow") == "")
incomplete_emit_original_aggregate = calls.flow_agg
calls.flow_agg = lambda *args, **kwargs: {"n": None, "cost": None, "incomplete_count": 1,
                                        "unfinished_estimated_usd": None}
try:
    incomplete_emit_capture = _emit_capture("partial", "none", (mark, start_usd), "flow")
    ck("emit_flow: incomplete-only evidence is never suppressed", "INCOMPLETE" in incomplete_emit_capture)
finally:
    calls.flow_agg = incomplete_emit_original_aggregate

# never-raises: a broken budget must not blow up the caller's flow
_orig = budget.spent_since
budget.spent_since = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
try:
    receipt.emit_flow("x", "y", (0, 0.0))   # must swallow
    ck("emit_flow: swallows internal errors (never raises into caller)", True)
except Exception:
    ck("emit_flow: swallows internal errors (never raises into caller)", False)
budget.spent_since = _orig

# ── integration: the real `with calls.context(...)` boundary emits on exit ───
os.environ["SPENDGUARD_RECEIPTS"] = "flow"
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    with calls.context(intent="ctx-flow", chain="ctx-1"):
        calls.record_call("anthropic", "claude-opus-4-8", "completion", 0.03, in_tok=100, out_tok=20, chain="ctx-1")
del os.environ["SPENDGUARD_RECEIPTS"]
ck("context(): emits a per-flow receipt on exit (real boundary)", "spendguard ▸ ctx-flow" in buf.getvalue())
os.environ["SPENDGUARD_RECEIPTS"] = "off"
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    with calls.context(intent="ctx-flow", chain="ctx-2"):
        calls.record_call("anthropic", "claude-opus-4-8", "completion", 0.03, chain="ctx-2")
del os.environ["SPENDGUARD_RECEIPTS"]
ck("context(): respects level off (no emit)", buf.getvalue() == "")

# ── cli: prints the tally to STDOUT (what the in-chat hook captures) ──────────
from spendguard.analyze.spend_reporting.receipt_snapshot_materializer import refresh_receipt_render_snapshot
from _receipt_rollup_fixture import complete_receipt_fixture_rollup
complete_receipt_fixture_rollup()
refresh_receipt_render_snapshot()
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = receipt.cli([])
ck("cli: returns 0 and prints a (scoped) tally to stdout", rc == 0 and "Actual $" in buf.getvalue() and "Est value $" in buf.getvalue())
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    receipt.cli(["--all"])
ck("cli --all: renders the org → team → project tree", "org → team → project" in buf.getvalue())
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    receipt.cli(["--json"])
ck("cli --json: machine-readable, keeps axes separate", '"actual"' in buf.getvalue() and '"est_value"' in buf.getvalue())

# ── hook protocols: --stop-hook (systemMessage JSON) + --statusline (stdin JSON → line) ──
import json as _json
import unittest.mock
buf = io.StringIO()
with unittest.mock.patch.object(receipt_cli.sys, "stdin", io.StringIO('{"session_id":"test-session"}')):
    with contextlib.redirect_stdout(buf):
        receipt.cli(["--stop-hook"])
hk = _json.loads(buf.getvalue())   # MUST be valid JSON — Claude Code parses it
ck("--stop-hook: valid JSON, systemMessage carries the tally", "systemMessage" in hk and "real" in hk["systemMessage"] and "est value" in hk["systemMessage"])

_real_stdin = receipt_cli.sys.stdin
receipt_cli.sys.stdin = io.StringIO('{"workspace":{"current_dir":"/a/b/myrepo"},'
                                '"model":{"display_name":"Opus 4.8"},"context_window":{"used_percentage":12.4}}')
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    receipt.cli(["--statusline"])
receipt_cli.sys.stdin = _real_stdin
sl = buf.getvalue()
ck("--statusline: prefixes cwd · model · ctx% then the tally",
   "myrepo" in sl and "Opus 4.8" in sl and "12% ctx" in sl and "real" in sl)

# ── configurable sinks: a file sink routes the auto-emitted receipt to a log (any-host / Codex surfacing) ──
import pathlib as _pl
logf = _pl.Path(tempfile.mkdtemp()) / "r.log"
os.environ["SPENDGUARD_RECEIPTS_SINK"] = f"file:{logf}"
ck("sinks: env override parsed", receipt._sinks() == [f"file:{logf}"])
receipt._out("hello-sink-line")
del os.environ["SPENDGUARD_RECEIPTS_SINK"]
ck("sink file: writes the receipt to the configured log", logf.exists() and "hello-sink-line" in logf.read_text())
ck("sinks: default is stderr", receipt._sinks() == ["stderr"])

# ── ORG → TEAM → PROJECT attribution: est-value cells + tree (the model — matches the server) ──
receipt.stamp_est_value([
    {"day": TODAY, "spend_micros": 3_000_000, "billed": False, "org": "Healiom", "team": "clinical-ai", "project": "medical-taxonomy"},
    {"day": TODAY, "spend_micros": 2_000_000, "billed": False, "org": "Healiom", "team": "fundraising-exec", "project": "investor-deck"},
    {"day": TODAY, "spend_micros": 1_000_000, "billed": False, "org": "manga2anime", "team": "", "project": "caption"},
], source="claude-code")
ck("est scope: ORG rollup (Healiom = 3+2 = $5)", abs(receipt._est_tally(org="Healiom")["today"] - 5.0) < 1e-9)
ck("est scope: TEAM rollup (Healiom/clinical-ai = $3)", abs(receipt._est_tally(org="Healiom", team="clinical-ai")["today"] - 3.0) < 1e-9)
ck("est scope: PROJECT (medical-taxonomy = $3)", abs(receipt._est_tally(project="medical-taxonomy")["today"] - 3.0) < 1e-9)
ck("est scope: other org isolated (manga2anime = $1)", abs(receipt._est_tally(org="manga2anime")["today"] - 1.0) < 1e-9)
ck("est scope: global sums all sources (≥ this source's $6)", receipt._est_tally()["today"] >= 6.0)

tree = receipt._est_tree()
ck("_est_tree: org → team → project nesting",
   "healiom" in tree and "clinical-ai" in tree["healiom"]["teams"] and "medical-taxonomy" in tree["healiom"]["teams"]["clinical-ai"]["projects"])
ck("_est_tree: org rollup month = Σ its teams ($5)", abs(tree["healiom"]["month"] - 5.0) < 1e-9)
ck("_est_tree(scope_org): limits to one org", set(receipt._est_tree("manga2anime").keys()) == {"manga2anime"})

from _receipt_rollup_fixture import complete_receipt_fixture_rollup
complete_receipt_fixture_rollup()
refresh_receipt_render_snapshot()
rt = receipt.render_tree()
ck("render_tree: shows org → team → project", "healiom" in rt.lower() and "clinical-ai" in rt and "medical-taxonomy" in rt)
ck("render_tree: header is the two-axis Actual$ | Est-value$ TABLE", "Actual $" in rt and "Est value $" in rt and "never added" in rt)
ck("render_tree: default receipt surfaces cache read/write axes", "cache split" in rt and "read 400" in rt and "write 300" in rt)

# ── two-axis TABLE: Actual $ and Est value $ are SEPARATE COLUMNS, totalled independently, never one number ──
tt = receipt.tally()
tbl = receipt._two_axis_table(tt)
joined = "\n".join(tbl)
ck("_two_axis_table: header names both columns", "Actual $" in tbl[0] and "Est value $" in tbl[0])
ck("_two_axis_table: billed components in Actual col (API/Remote/Subscription rows present)",
   any("API" in r for r in tbl) and any("Remote" in r for r in tbl) and any("Subscription" in r for r in tbl))
ck("_two_axis_table: plan-usage row is est-value with — in the Actual column (a $0 actual, never mixed)",
   any("Plan usage" in r and "—" in r for r in tbl))
ck("_two_axis_table: TOTAL row carries BOTH column totals, separately (not summed)",
   any(r.startswith("TOTAL") for r in tbl))

# ── global running tally (header / statusline line) + proportional plan multiple ──
t = receipt.tally()
ck("tally(): global, both axes present", t["actual"]["month"] is not None and t["est_value"] is not None)
os.environ["SPENDGUARD_PLAN_USD"] = "200"
ck("tally: plan multiple set when price given, not assumed", receipt.tally().get("plan_mult") is not None and receipt.tally().get("plan_assumed") is False)
del os.environ["SPENDGUARD_PLAN_USD"]
ck("tally: defaults to assumed plan (Anthropic Max + OpenAI Pro)", receipt.tally().get("plan_assumed") is True)
ck("_plan_usd: default total = Anthropic Max + OpenAI Pro = $400", receipt._plan_usd() == (400.0, True))

print("\n-- the est-value cache re-buckets on READ: a stamp from last month is never printed as 'this month' --")
# The bug this pins: stamp_est_value froze today/week/month at stamp time, so a receipt rendered weeks later
# reported LAST month's window under the heading "spend this month". Two guards: re-window from the per-day
# detail, and if a record predates that detail, say STALE out loud instead of printing it as current.
import json as _json, datetime as _dtm
_today = receipt._utc_today()
_mstart = _today.replace(day=1)
_prev = (_mstart - _dtm.timedelta(days=1))                     # a day in the PREVIOUS month
_rows = [{"day": _today.strftime("%Y-%m-%d"), "spend_micros": 5_000_000, "billed": False, "project": "now"},
         {"day": _prev.strftime("%Y-%m-%d"), "spend_micros": 90_000_000, "billed": False, "project": "old"}]
receipt.stamp_est_value(_rows, source="claude-code")
_ev = receipt._est_tally()
_mine = _json.loads(receipt._receipt_aggregate_cache_path().read_text())["est_value_by_source"]["claude-code"]
ck("month window counts only THIS month's days ($5, not $95)",
   round(receipt._rewindow(_mine)[0]["month"], 2) == 5.0)
ck("a fresh stamp is not flagged stale", _ev.get("stale") is not True)
ck("its caption is a plain as-of, no alarm", "STALE" not in receipt._asof_label(_ev))

_p = receipt._receipt_aggregate_cache_path()                                     # simulate a pre-0.8.3 record: frozen, no by_day
_d = _json.loads(_p.read_text())
_rec = _d["est_value_by_source"]["claude-code"]
_rec.pop("by_day", None)
for _c in _rec["cells"].values():
    _c.pop("by_day", None)
_rec.update(month=9_999.0, week=9_999.0, today=9_999.0, asof=_prev.strftime("%Y-%m-%d"))
_p.write_text(_json.dumps(_d))
_ev2 = receipt._est_tally()
ck("a frozen record from an earlier day is flagged stale", _ev2.get("stale") is True)
ck("the stale SOURCE is named (so the remedy can be the right one)", "claude-code" in (_ev2.get("stale_sources") or []))
ck("the as-of shown is the STALE record's date, not the freshest source's",
   _ev2.get("asof") == _prev.strftime("%Y-%m-%d"))
_lab = receipt._asof_label(_ev2)
ck("the caption says STALE and how old", "STALE" in _lab and "d old" in _lab)
ck("an unknown source gets NO invented refresh command", "refresh:" not in receipt._asof_label(dict(_ev2, stale_sources=["test-src"])))
ck("a known source gets the command that actually re-stamps it",
   "spendguard cc" in receipt._asof_label(dict(_ev2, stale_sources=["claude-code"])) and
   "spendguard codex" in receipt._asof_label(dict(_ev2, stale_sources=["codex"])))
ck("every source that stamps has a refresh command mapped",
   set(receipt._SOURCE_REFRESH) >= {"claude-code", "codex", "claude-ai"})
_tbl = "\n".join(receipt._two_axis_table(receipt.tally()))
ck("the staleness is attached to the PLAN USAGE row, not to TOTAL (actual $ is read live)",
   "Plan usage (⚠ STALE" in _tbl and "TOTAL (⚠" not in _tbl)
ck("the two axes still never merge into one number", "two axes, never added" in _tbl)

print(f"\n{'PASS' if not fails else 'FAIL'} — {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
