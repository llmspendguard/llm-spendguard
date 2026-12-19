"""CLI commands and host installers for spend receipts.

After every gated FLOW (a `with spendguard.context(...)` block, a batch submit, or a CLI command) we emit one
compact summary: what ran, input/output tokens, estimate → actual cost, and the running daily/weekly/monthly tally.
Per-FLOW, never per-call — a chat loop fires hundreds of tiny calls and a receipt each would be noise; we aggregate
at the flow boundary (see `_call_corpus_accessors.resolve_calls_context`).

TWO AXES, NEVER SUMMED (the invariant the whole system enforces):
  • ACTUAL-$   — billed workload (batch + realtime + GPU). Reconciles to provider truth. Source: the gate ledger
                 (`budget.resolve_spent_since`) — always-on, no admin key, zero LLM.
  • EST-VALUE  — Claude Code / claude.ai usage value: what it WOULD cost at API rates, NOT money billed. Source:
                 the ledger's est_chat_usd axis; cached transcript miners cover sources without ledger rows,
                 with an "as-of" date so their freshness stays visible.

Verbosity (config `receipts` / env `SPENDGUARD_RECEIPTS`): off | footer | flow | verbose.
  off     — emit nothing.
  footer  — only the running tally (used by the CLI / the Claude Code Stop hook).
  flow    — a per-flow block + the tally (default).
  verbose — flow + tally + a learned tip + the caller.

Auto-emit (flow boundaries) goes to STDERR so it never corrupts a script's stdout / piped data. The explicit
`spendguard receipt` command prints to STDOUT — that's what the Claude Code Stop hook captures to surface in-chat.
Cost: a local sqlite read + a small JSON read. Safe to emit always; it never spends and never needs a key.
"""
from __future__ import annotations

from ...capability_cli_parsing import registered_cli_option_token
from ...interface import registered_cli_command_name

import json
import logging
import os
import pathlib
import sys
import time
import shlex

from ... import config
from ...sources import CLAUDE_CODE_SOURCE, CODEX_SOURCE

from .receipt_tally import (
    ReceiptPlanAllocationRefused as ReceiptPlanAllocationRefused,
    _est_tree as _est_tree,
    _windows as _windows,
    tally as tally,
)


STOP_RECEIPT_SESSION_RETENTION = 64
STOP_RECEIPT_CACHE_NAME = "stop_receipt_cache.json"
STOP_RECEIPT_RENDERER_NAME = "stop_receipt_renderer.py"

# ── rendering ─────────────────────────────────────────────────────────────--
from .receipt_render import (
    render_line as render_line,
    _conv_org as _conv_org,
    render_tree as render_tree,
)

from .receipt_emit import (
    _write_statusline_cache as _write_statusline_cache,
    _cached_tally_line as _cached_tally_line,
    _compaction_hint as _compaction_hint,
    _compaction_nudge as _compaction_nudge,
)


# The FAST status line — a standalone script the installer drops at HOME/statusline.py and points Claude Code's
# statusLine at. It reads the cached tally + the session prefix and prints, with NO spendguard import, so it renders
# in ~50ms instead of ~1s (the spendguard package import). The cache is kept fresh by `receipt --stop-hook` each turn.
_STATUSLINE_SCRIPT = r'''#!/usr/bin/env python3
"""spendguard fast status line — reads the cached tally + session prefix, prints. NO spendguard import (~50ms)."""
import sys, os, json
HOME = os.environ.get("SPENDGUARD_HOME") or os.path.expanduser("~/.spendguard")
info = {}
try:
    if not sys.stdin.isatty():
        info = json.loads(sys.stdin.read() or "{}")
except Exception:
    info = {}
bits = []
cwd = (info.get("workspace") or {}).get("current_dir") or info.get("cwd") or ""
if cwd:
    bits.append(os.path.basename(str(cwd).rstrip("/")))
model = (info.get("model") or {}).get("display_name")
if model:
    bits.append(str(model))
cw = info.get("context_window") or info.get("contextWindow") or {}
pct = cw.get("used_percentage") if isinstance(cw, dict) else None
if isinstance(pct, (int, float)):
    bits.append("%.0f%% ctx" % float(pct))
prefix = "  ·  ".join(bits)
line = ""
try:
    with open(os.path.join(HOME, "statusline_tally.cache"), encoding="utf-8") as fh:
        line = fh.read().strip()
except Exception:
    line = ""
nudge = ""
try:
    tp = info.get("transcript_path") or info.get("transcriptPath")
    if tp and os.path.exists(tp):
        with open(tp, "rb") as f:
            f.seek(0, 2); sz = f.tell(); f.seek(max(0, sz - 65536))
            tail = f.read().decode("utf-8", "ignore")
        ctx = 0
        for ln in reversed(tail.splitlines()):
            if '"usage"' not in ln:
                continue
            try:
                o = json.loads(ln)
            except Exception:
                continue
            u = ((o.get("message") or {}).get("usage")) or {}
            if u:
                ctx = int(u.get("input_tokens",0) or 0)+int(u.get("cache_read_input_tokens",0) or 0)+int(u.get("cache_creation_input_tokens",0) or 0)
                break
        if ctx:
            hint = {}
            try:
                with open(os.path.join(HOME, "compaction_hint.json")) as hf:
                    hint = json.load(hf)
            except Exception:
                hint = {}
            if ctx >= int(hint.get("threshold_tokens") or 100000):
                nudge = "  ·  ⚠ %dK tok/turn · /compact (guided)" % (ctx // 1000)   # no savings multiplier (see receipt.py)
except Exception:
    nudge = ""
sys.stdout.write((prefix + "  ·  " if prefix else "") + line + nudge + "\n")
'''


def _by_intent_report(args) -> int:
    """`spendguard receipt --by-intent [--today|--week|--all|--since YYYY-MM-DD] [--json]` — billed LLM $ grouped by
    the forensic intent label, sorted by cost. The caller had to query spend.db by hand to see this; now it is a
    command. The Σ over intents reconciles EXACTLY with the receipt's real-$ API line for the same window (budget.
    by_intent reuses spent_since's countable filter). Default window: month-to-date (the headline window)."""
    return _by_intent_report_to_stream(args)


def _by_intent_report_to_stream(args, output=None):
    since = args[args.index(registered_cli_option_token('receipt/--since')) + 1] if registered_cli_option_token('receipt/--since') in args and args.index(registered_cli_option_token('receipt/--since')) + 1 < len(args) else None
    return _render_intent_receipt_to_stream(today_only=registered_cli_option_token('receipt/--today') in args, week_only=registered_cli_option_token('receipt/--week') in args,
                                       all_time=registered_cli_option_token('receipt/--all') in args, since_override=since, as_json=registered_cli_option_token('receipt/--json') in args, output=output)


def render_intent_spend_receipt(*, today_only: bool = False, week_only: bool = False,
                                all_time: bool = False, since_override: str | None = None, as_json: bool = False) -> int:
    """Render background-materialised intent totals."""
    from .receipt_snapshot_reader import read_receipt_render_snapshot, receipt_snapshot_freshness
    from .receipt_tally import _receipt_aggregate_cache_path
    snapshot = read_receipt_render_snapshot(_receipt_aggregate_cache_path())
    if snapshot is None:
        print(json.dumps({"incomplete": True, "reason": "Receipt not yet computed"}) if as_json
              else "Receipt not yet computed")
        return 0
    if not as_json:
        print(receipt_snapshot_freshness(snapshot)[0])
    return _render_intent_receipt_to_stream(today_only=today_only, week_only=week_only, all_time=all_time,
                                            since_override=since_override, as_json=as_json, snapshot=snapshot)


def _render_intent_receipt_to_stream(*, today_only=False, week_only=False, all_time=False,
                                     since_override=None, as_json=False, output=None, snapshot=None):
    """Render intent totals, with an explicit destination for JSON output."""
    today, week, month = _windows()
    since, wlabel = month, "month-to-date"
    if today_only:
        since, wlabel = today, "today"
    elif week_only:
        since, wlabel = week, "rolling 7d"
    elif all_time:
        since, wlabel = None, "all time"
    if since_override is not None:
        since = since_override
        wlabel = "since " + since
    if snapshot is None:
        import spendguard.manage.admission.admission_accessors as budget
        rows = budget.resolve_by_intent(since=since)
    else:
        by_day = snapshot.get("intent_by_day")
        if not isinstance(by_day, dict) or "error" in by_day:
            message = "Intent totals not yet computed"
            from .receipt_snapshot_reader import receipt_snapshot_freshness
            print(json.dumps({"incomplete": True, "reason": message, "as_of": snapshot.get("as_of"),
                              "stale": receipt_snapshot_freshness(snapshot)[1]}) if as_json else message, file=output)
            return 0
        rows = {}
        for day, intents in by_day.items():
            if since is not None and day < since:
                continue
            for intent, value in intents.items():
                entry = rows.setdefault(intent, {"cost": 0.0, "calls": 0})
                entry["cost"] += value["cost"]
                entry["calls"] += value["calls"]
    items = sorted(rows.items(), key=lambda kv: -kv[1]["cost"])
    total = sum(v["cost"] for _, v in items)
    calls = sum(v["calls"] for _, v in items)
    if as_json:
        result = {"window": wlabel, "since": since, "total_usd": total, "calls": calls,
                  "by_intent": dict(items)}
        if snapshot is not None:
            from .receipt_snapshot_reader import receipt_snapshot_freshness
            result["as_of"] = snapshot.get("as_of")
            result["stale"] = receipt_snapshot_freshness(snapshot)[1]
        print(json.dumps(result, indent=2), file=output)
        return 0
    print(f"billed LLM $ by intent · {wlabel}  (Σ reconciles with the receipt's API line)")
    if not items:
        print("  (no countable LLM spend in this window)")
        return 0
    w = max((len(k) for k, _ in items), default=6)
    for name, v in items:
        print(f"  {name:<{w}}  ${v['cost']:>11,.4f}  · {v['calls']:>7,} call{'' if v['calls'] == 1 else 's'}")
    print(f"  {'TOTAL':<{w}}  ${total:>11,.4f}  · {calls:>7,} calls")
    return 0


def _receipt_residency_lines(command):
    from ... import claudecode
    return claudecode.residency_summary_lines(command)






def _receipt_tree_with_refresh(unavailable, **kwargs):
    from .receipt_cli_availability import _receipt_refresh_notice
    from .receipt_section_output import _RECEIPT_SECTION_FAILURES
    rendered = render_tree(**kwargs)
    if unavailable is not None:
        _RECEIPT_SECTION_FAILURES.get().append(unavailable)
        rendered += "\n" + _receipt_refresh_notice(unavailable)
    return rendered




def _receipt_stop_hook(refresh_failure):
    from .receipt_cli_availability import _receipt_hook_input
    # Claude Code Stop hook: `systemMessage` is the ONLY hook output the user sees — the global tally line,
    # PLUS, when the CURRENT session is bloated, the ready-to-paste EFFECTIVE /compact prompt to run.
    info, _input_failure = _receipt_hook_input()
    _hook_failures = []
    _line = render_line(tally())
    _write_statusline_cache(_line)          # refresh the FAST status line's cache each turn (cheap render reads it)
    _compaction_hint()                      # refresh the compaction nudge's account-level hint (self-caches hourly)
    _msg = _line
    _hook_context = None
    try:
        from ... import config as _cfg, compaction
        from ... import claudecode as _cc_residency
        _sid = info.get("session_id") or info.get("sessionId")
        _codex_host = os.getenv("SPENDGUARD_HOOK_HOST") == "codex"
        if _codex_host:
            from ...codex import codex_hook_context_trajectory
            _trajectory = codex_hook_context_trajectory(info)
            _res_lines = [f"Codex residency: {_trajectory['current']:,} current input tokens; "
                          f"{_trajectory['turns']} turns ({_trajectory['model']})."]
        else:
            _res_lines = _cc_residency.residency_summary_lines(registered_cli_command_name('residency_refresh'), _sid)
        if _res_lines:
            _msg += "\n" + "\n".join(_res_lines)
        _nud = None if _codex_host else _compaction_nudge(info, str(_cfg.HOME), once=True)
        if _nud:
            _compact = compaction.compact_snippet()
            _msg = _line + "\n" + _nud + "\n→ paste to compact well:  " + _compact
            _hook_context = _nud + "\nProactive compaction action: " + _compact
    except Exception as error:
        from .receipt_section_output import ReceiptSectionUnavailable
        unavailable = ReceiptSectionUnavailable(error)
        _hook_failures.append(unavailable)
        _msg += f"\nStop hook context unavailable: {unavailable.reason}"
    for failure, label in ((refresh_failure, "Lane value refresh"), (_input_failure, "Stop hook input")):
        if failure is not None:
            _hook_failures.append(failure)
            _msg += f"\n{label} unavailable: {failure.reason}"
    if _hook_failures:
        _msg += "\nReceipt incomplete: one or more sections unavailable"
    _output = {"systemMessage": _msg}
    if _hook_context:
        _output["hookSpecificOutput"] = {"hookEventName": "Stop", "additionalContext": _hook_context}
    if os.getenv("SPENDGUARD_STOP_REFRESH") == "1":
        _session = info.get("session_id") or info.get("sessionId") or ""
        def _store_stop_receipt_cache(data):
            sessions = data.get("sessions", {})
            # This receipt-cache stamp is persisted.
            sessions[_session] = {"updated_at": time.time(), "output": _output}
            ordered = sorted(sessions, key=lambda key: sessions[key].get("updated_at", 0), reverse=True)
            return {"sessions": {key: sessions[key] for key in ordered[:STOP_RECEIPT_SESSION_RETENTION]}}
        config.update_json(config.HOME / STOP_RECEIPT_CACHE_NAME, _store_stop_receipt_cache)
    print(json.dumps(_output))
    return 0


def _receipt_lane_refresh():
    from .receipt_cli_availability import _load_receipt_lane_refresh
    return _load_receipt_lane_refresh()


def _print_snapshot_intent_cli(args, snapshot, marker, has):
    if snapshot is None:
        print(json.dumps({"incomplete": True, "reason": marker}) if has("--json") else marker)
        return 0
    since_flag = registered_cli_option_token("receipt/--since")
    since = args[args.index(since_flag) + 1] if since_flag in args and args.index(since_flag) + 1 < len(args) else None
    if not has("--json"):
        print(marker)
    return _render_intent_receipt_to_stream(today_only=has("--today"), week_only=has("--week"),
                                            all_time=has("--all"), since_override=since,
                                            as_json=has("--json"), snapshot=snapshot)


def _print_snapshot_json_cli(snapshot, marker, stamp, stale):
    if snapshot is None:
        print(json.dumps({"incomplete": True, "reason": marker}))
    else:
        cells = snapshot.get("est_cells")
        tree = _est_tree(cells=cells) if isinstance(cells, list) else None
        print(json.dumps({"tally": snapshot.get("tally"), "tree": tree,
                          "intent_family_caps": snapshot.get("intent_family_caps"), "as_of": stamp,
                          "stale": stale, "incomplete": bool(snapshot.get("failures")),
                          "failures": snapshot.get("failures") or []}, indent=2))
    return 0


def _print_snapshot_statusline_cli(line):
    from .receipt_cli_availability import _receipt_hook_input
    info, _ = _receipt_hook_input()
    cwd = (info.get("workspace") or {}).get("current_dir") or info.get("cwd") or ""
    model = (info.get("model") or {}).get("display_name")
    cw = info.get("context_window") or info.get("contextWindow") or {}
    pct = cw.get("used_percentage") if isinstance(cw, dict) else None
    bits = [os.path.basename(str(cwd).rstrip("/"))] if cwd else []
    if model:
        bits.append(str(model))
    if isinstance(pct, (int, float)):
        bits.append(f"{pct:.0f}% ctx")
    print(("  ·  ".join(bits) + "  ·  " if bits else "") + line)
    return 0


def _render_receipt_snapshot_cli(args):
    """Render the materialised receipt without opening its source databases."""
    from .receipt_cli_availability import _receipt_hook_input
    from .receipt_render import render_materialised_receipt_tree
    from .receipt_snapshot_reader import (read_receipt_render_snapshot, receipt_snapshot_freshness,
                                          receipt_stop_snapshot_output)
    from .receipt_tally import _receipt_aggregate_cache_path

    def has(option):
        return registered_cli_option_token("receipt/" + option) in args

    snapshot = read_receipt_render_snapshot(_receipt_aggregate_cache_path())
    stamp = snapshot.get("as_of") if snapshot else None
    marker, stale = receipt_snapshot_freshness(snapshot)
    org_flag = registered_cli_option_token("receipt/--org")
    scope_failures = []
    global_mode = any(has(option) for option in ("--by-intent", "--json", "--line", "--statusline", "--stop-hook"))
    if snapshot and not has("--all") and not global_mode:
        for name in ("project", "org"):
            if name == "org" and org_flag in args:
                continue
            value = snapshot.get(name)
            if isinstance(value, dict) and value.get("error"):
                scope_failures.append(f"Receipt {name} scope unavailable: {value['error']}")
    if scope_failures:
        message = "\n".join(scope_failures + ["Receipt incomplete", marker])
        if has("--stop-hook"):
            print(json.dumps({"systemMessage": message}))
        elif has("--json"):
            print(json.dumps({"incomplete": True, "failures": scope_failures, "as_of": stamp, "stale": stale}))
        else:
            print(message)
        return 0
    if has("--by-intent"):
        return _print_snapshot_intent_cli(args, snapshot, marker, has)
    if has("--json"):
        return _print_snapshot_json_cli(snapshot, marker, stamp, stale)
    t = snapshot.get("tally") if snapshot else None
    diagnostics = snapshot.get("diagnostics") or {} if snapshot else {}
    health = diagnostics.get("reliability_health")
    line = (render_line(t, reliability_health=health if isinstance(health, str) else "")
            if isinstance(t, dict) and "error" not in t else "Receipt not yet computed")
    if isinstance(t, dict) and t.get("error"):
        line = f"Spend tally unavailable: {t['error']}"
    line += "  ·  " + marker
    if has("--stop-hook"):
        info, failure = _receipt_hook_input()
        if not isinstance(info, dict):
            info = {}
            from .receipt_section_output import ReceiptSectionUnavailable
            failure = ReceiptSectionUnavailable(ValueError("expected an object"))
        print(json.dumps(receipt_stop_snapshot_output(snapshot, info, failure.reason if failure else None,
                                                      os.getenv("SPENDGUARD_HOOK_HOST"))))
        return 0
    if has("--statusline"):
        return _print_snapshot_statusline_cli(line)
    if has("--line"):
        print(line)
        for failure in snapshot.get("failures", []) if snapshot else []:
            print(f"Receipt section unavailable: {failure} · Receipt incomplete")
        return 0
    if snapshot is None:
        print(marker)
        return 0
    scope = None if has("--all") else snapshot.get("org")
    if org_flag in args and args.index(org_flag) + 1 < len(args):
        scope = args[args.index(org_flag) + 1]
    if has("--all"):
        project = None
    else:
        from ...manage.admission import receipt_flow_project
        try:
            project = receipt_flow_project()
        except Exception as error:
            from .receipt_section_output import ReceiptSectionUnavailable
            unavailable = ReceiptSectionUnavailable(error)
            print(f"Receipt project scope unavailable: {unavailable.reason}\nReceipt incomplete\n{marker}")
            return 0
    cells = snapshot.get("est_cells")
    if scope and isinstance(cells, list) and not _est_tree(scope, cells=cells):
        scope = None
    print(render_materialised_receipt_tree(snapshot, scope_org=scope if isinstance(scope, str) else None,
                                           project=project if isinstance(project, str) else None))
    failures = snapshot.get("lane_failures")
    if isinstance(failures, list):
        for failure in failures:
            print(failure)
    else:
        print("Lane failures not yet computed")
    print("\nRESIDENCY (latest Claude Code session)")
    residency = snapshot.get("residency")
    if isinstance(residency, list):
        for entry in residency:
            print("  " + entry)
    else:
        print("  Not yet computed")
    failures = snapshot.get("failures") or []
    if failures:
        for failure in failures:
            print(f"Receipt section unavailable: {failure}")
        print("Receipt incomplete: one or more sections unavailable")
    print(marker)
    return 0


def cli(args) -> int:
    """`spendguard receipt [--footer|--flow|--json|--by-intent]` → prints the running tally to STDOUT (default
    --footer). This is what the Claude Code Stop hook runs to surface the tally in-chat; also handy to check the tally
    any time. `--by-intent` instead breaks billed LLM $ down by the forensic intent label.
    Incomplete receipts identify unavailable sections in their body."""
    from .receipt_cli_availability import _receipt_hook_input, _receipt_refresh_notice
    args = list(args or [])
    if (any(registered_cli_option_token('receipt/' + option) in args
            for option in ('--by-intent', '--json'))
            or not any(registered_cli_option_token('receipt/' + option) in args
                       for option in ('--precompact-hook', '--sessionstart-hook'))):
        return _render_receipt_snapshot_cli(args)
    refresh_failure = None if registered_cli_option_token('receipt/--statusline') in args else _receipt_lane_refresh()

    def _arg(flag):
        return args[args.index(flag) + 1] if flag in args and args.index(flag) + 1 < len(args) else None

    def _cur_project():
        try:
            import spendguard.manage.admission.admission_accessors as budget
            return budget.resolve__project() or None
        except Exception as error:
            from .receipt_section_output import ReceiptSectionUnavailable
            return ReceiptSectionUnavailable(error)

    if registered_cli_option_token('receipt/--by-intent') in args:        # a MANUAL breakdown — handled BEFORE the hook-safe try (a real error should
        if refresh_failure is not None:
            if registered_cli_option_token('receipt/--json') in args:
                import io
                captured = io.StringIO()
                result = _by_intent_report_to_stream(args, output=captured)
                report = json.loads(captured.getvalue())
                report.update(incomplete=True, lane_value_refresh=refresh_failure)
                print(json.dumps(report, indent=2))
                return result
            print(_receipt_refresh_notice(refresh_failure))
            print("Receipt incomplete: one or more sections unavailable")
        return _by_intent_report(args)   # surface here, not be swallowed into the silent return-0 a status line needs)

    try:
        if registered_cli_option_token('receipt/--json') in args:
            from spendguard.manage.admission import intent_family_budget_statuses
            result = {"tally": tally(), "tree": _est_tree(None),
                      "intent_family_caps": intent_family_budget_statuses()}
            if refresh_failure is not None:
                result.update(incomplete=True, lane_value_refresh=refresh_failure)
            print(json.dumps(result, indent=2))
            return 0
        if registered_cli_option_token('receipt/--stop-hook') in args:
            return _receipt_stop_hook(refresh_failure)
        if registered_cli_option_token('receipt/--precompact-hook') in args:
            # Claude Code PreCompact cannot inject context. Record the event + digest for SessionStart(compact), then
            # emit only a schema-valid, silent acknowledgement.
            info, _ = _receipt_hook_input()
            from ... import compaction
            compaction.record_precompact(info)
            print(json.dumps({"suppressOutput": True}))
            return 0
        if registered_cli_option_token('receipt/--sessionstart-hook') in args:
            # Claude Code SessionStart(compact): measure post-context and re-inject the WHOLE digest that PreCompact
            # persisted. Other SessionStart sources receive no directive.
            info, _ = _receipt_hook_input()
            from ... import compaction
            compaction.record_sessionstart(info)
            if info.get("source") == "compact":
                digest = compaction.preservation_digest(info)
                print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                    "additionalContext": "POST-COMPACTION PRESERVATION PINS — still in force:\n" + digest}}))
            return 0
        if registered_cli_option_token('receipt/--statusline') in args:
            # Claude Code statusLine: session JSON on stdin; prepend cwd · model · ctx% to the global one-line tally.
            info, _ = _receipt_hook_input()
            cwd = (info.get("workspace") or {}).get("current_dir") or info.get("cwd") or ""
            bits = []
            if cwd:
                bits.append(os.path.basename(str(cwd).rstrip("/")))
            model = (info.get("model") or {}).get("display_name")
            if model:
                bits.append(str(model))
            cw = info.get("context_window") or info.get("contextWindow") or {}
            pct = cw.get("used_percentage") if isinstance(cw, dict) else None
            if pct is not None:
                try:
                    bits.append(f"{float(pct):.0f}% ctx")
                except Exception:
                    pass
            prefix = "  ·  ".join(bits)
            from ... import config as _cfg
            _nudge = _compaction_nudge(info, str(_cfg.HOME))
            print((prefix + "  ·  " if prefix else "") + _cached_tally_line() + ("  ·  " + _nudge if _nudge else ""))
            return 0
        if registered_cli_option_token('receipt/--line') in args:                          # compact one-line global tally (scripting)
            line = render_line(tally())
            if refresh_failure is not None:
                line += "  ::  " + _receipt_refresh_notice(refresh_failure) + " · Receipt incomplete"
            print(line)
            return 0
        # the ORG → TEAM → PROJECT tree: --all = every org · --org X = one org · default = the connection's org,
        # falling back to ALL when that org has no attributed value (its taxonomy org may differ from the conn org).
        scope = None if registered_cli_option_token('receipt/--all') in args else (_arg(registered_cli_option_token('receipt/--org')) if registered_cli_option_token('receipt/--org') in args else _conv_org())
        from .receipt_section_output import emit_tree_receipt_sections
        return emit_tree_receipt_sections(scope, None if registered_cli_option_token('receipt/--all') in args else _cur_project(),
                                          _est_tree, lambda **kwargs: _receipt_tree_with_refresh(refresh_failure, **kwargs),
                                          _receipt_residency_lines)
    except ReceiptPlanAllocationRefused as allocation_error:
        logging.getLogger(__name__).exception("Contextual receipt allocation refused: %r", allocation_error)
        raise
    except Exception as error:
        from .receipt_section_output import emit_receipt_cli_failure
        emit_receipt_cli_failure(error, registered_cli_option_token('receipt/--json') in args,
                                 registered_cli_option_token('receipt/--stop-hook') in args)
        return 0


# ── host installers — manage WHERE the always-on tally surfaces (reproducible, removable) ─────────
def _spendguard_bin():
    import shutil
    return shutil.which("spendguard") or str(pathlib.Path(sys.prefix) / "bin" / "spendguard")


def stop_receipt_upgrade_notice():
    """Report a previously installed slow Stop receipt when present."""
    settings = pathlib.Path.home() / ".claude" / "settings.json"
    try:
        data = json.loads(settings.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        from .receipt_section_output import ReceiptSectionUnavailable
        unavailable = ReceiptSectionUnavailable(exc)
        return f"  receipt hook: unable to inspect settings: {unavailable.reason}"
    for group in data.get("hooks", {}).get("Stop", []):
        for hook in group.get("hooks", []):
            if hook.get("command", "").endswith("receipt --stop-hook"):
                return "  receipt hook: slow legacy Stop hook; upgrade: spendguard install-receipts"
    return None


def _install_claude_code(remove=False):
    import shutil
    sg = _spendguard_bin()
    p = pathlib.Path.home() / ".claude" / "settings.json"
    cfg = {}
    if p.exists():
        from .receipt_section_output import ReceiptSectionUnavailable, read_receipt_install_settings
        cfg = read_receipt_install_settings(p)
        if isinstance(cfg, ReceiptSectionUnavailable):
            print(f"Receipt installation unavailable: {cfg.reason}", file=sys.stderr)
            return 1
        shutil.copy(p, p.with_suffix(".json.bak"))      # reversible
    if remove:
        _sl = (cfg.get("statusLine") or {}).get("command", "")
        if _sl.endswith("receipt --statusline") or _sl.endswith("statusline.py"):
            cfg.pop("statusLine", None)
        hooks = cfg.get("hooks") or {}
        # Keep other hooks in each group while removing spendguard's installed commands.
        for event, suffix in (("Stop", "receipt --stop-hook"),
                              ("PreCompact", "receipt --precompact-hook"),
                              ("SessionStart", "receipt --sessionstart-hook")):
            groups = []
            for group in hooks.get(event) or []:
                kept = [hook for hook in (group.get("hooks") or []) if not
                        (hook.get("command", "").endswith(suffix) or
                         (event == "Stop" and STOP_RECEIPT_RENDERER_NAME in hook.get("command", "")))]
                if kept:
                    groups.append({**group, "hooks": kept})
            if event in hooks:
                if groups:
                    hooks[event] = groups
                else:
                    hooks.pop(event, None)
        if not hooks:
            cfg.pop("hooks", None)
        action = "removed"
    else:
        # FAST status line: drop a standalone no-import script and point statusLine at it (~50ms vs the ~1s spendguard
        # package import per repaint). Its cache is refreshed every turn by the --stop-hook below; with no cache yet it
        # degrades to just the session prefix. Falls back to the heavy `receipt --statusline` only if the drop fails.
        _script = config.HOME / "statusline.py"
        try:
            config.HOME.mkdir(parents=True, exist_ok=True)
            _script.write_text(_STATUSLINE_SCRIPT)
            _cmd = f"{sys.executable} {_script}"
        except Exception:
            _cmd = f"env SPENDGUARD_NO_AUTOINSTALL=1 {sg} receipt --statusline"
        cfg["statusLine"] = {"type": "command", "command": _cmd, "padding": 0}
        _renderer = config.HOME / STOP_RECEIPT_RENDERER_NAME
        _renderer.write_text(pathlib.Path(__file__).with_name(STOP_RECEIPT_RENDERER_NAME).read_text())
        _reader_name = "receipt_snapshot_reader.py"
        (config.HOME / _reader_name).write_text(pathlib.Path(__file__).with_name(_reader_name).read_text())
        _fast_command = " ".join(shlex.quote(part) for part in
                                 (sys.executable, "-S", "-I", str(_renderer), sg))
        stop = cfg.setdefault("hooks", {}).setdefault("Stop", [])
        for group in stop:
            group["hooks"] = [h for h in group.get("hooks", []) if not
                              (h.get("command", "").endswith("receipt --stop-hook") or
                               STOP_RECEIPT_RENDERER_NAME in h.get("command", ""))]
        stop[:] = [group for group in stop if group.get("hooks")]
        stop.append({"hooks": [{"type": "command", "command": _fast_command, "timeout": 5}]})
        # Preserve existing hooks while installing the paired compaction lifecycle hooks.
        for event, suffix, timeout, options in (
            ("PreCompact", "receipt --precompact-hook", 10, {}),
            ("SessionStart", "receipt --sessionstart-hook", 5, {"matcher": "compact"}),
        ):
            groups = cfg.setdefault("hooks", {}).setdefault(event, [])
            if not any(h.get("command", "").endswith(suffix) for g in groups for h in (g.get("hooks") or [])):
                groups.append({**options, "hooks": [{"type": "command",
                               "command": f"env SPENDGUARD_NO_AUTOINSTALL=1 {sg} {suffix}",
                               "timeout": timeout}]})
        action = "installed"
    p.parent.mkdir(parents=True, exist_ok=True)
    config.update_json(p, lambda _d: cfg)
    # The residency nudge is another Claude Code receipt/context surface. Install it through this same host
    # integration entrypoint so one reversible command owns all of spendguard's Claude Code hooks.
    from spendguard.manage.admission.admission_accessors import resolve_install_residency_gate as install_residency_gate
    install_residency_gate(settings_path=p, uninstall=remove, executable=sg)
    print(f"{action} spendguard receipts for Claude Code → {p}")
    print("  restart Claude Code to apply" + ("" if remove else "  (status-line footer + per-turn notice)")
          + (f"  ·  backup: {p.with_suffix('.json.bak').name}" if p.with_suffix('.json.bak').exists() else ""))
    return 0


def install_cli(args):
    """`spendguard install-receipts [--host claude-code|codex] [--remove]` — manage the always-on in-chat tally."""
    args = list(args or [])
    host = CLAUDE_CODE_SOURCE
    if registered_cli_option_token('install-receipts/--host') in args:
        try:
            host = args[args.index(registered_cli_option_token('install-receipts/--host')) + 1]
        except IndexError:
            pass
    remove = registered_cli_option_token('install-receipts/--remove') in args
    if host in (CLAUDE_CODE_SOURCE, "claude", "cc"):
        return _install_claude_code(remove=remove)
    if host == CODEX_SOURCE:
        # Codex has no in-chat hook: its `notify` runs a program but does NOT render output in the transcript
        # (and is usually already taken). Use the inline receipt + a file sink any pane/editor can show.
        print("Codex has no Claude-Code-style in-chat hook. spendguard already TRACKS Codex (channel=codex, "
              "billed=false → est-value) via `spendguard codex show`. To surface the tally, use a file sink:")
        print("  spendguard config set receipts.sinks 'stderr,file:~/.spendguard/receipt.log'")
        print("then tail/show ~/.spendguard/receipt.log in a pane or editor. `spendguard receipt` prints it on demand.")
        return 0
    print(f"unknown host '{host}' (supported: claude-code | codex)")
    return 1
