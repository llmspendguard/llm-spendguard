"""Work-done layer — the CONTEXT for spend. Aggregates, per day/week/month and per project, the WORK that was
accomplished, so spend reads as "spent $X, and here's what got done." Pairs with the ledger on the same day axis.

TIER 1 (this module, FREE + deterministic): git commit subjects across the known repos + the intents/counts of
LLM batches run (the local call corpus). No diffs, no prompts — just commit subjects + intent labels + counts.
TIER 2 (separate, caged + opt-in): an LLM pass synthesizes a day's raw activity into a readable narrative
("Built the per-row UID layer; reconciled GPU attribution") — estimate-first under caps.meta, never auto-runs.

  spendguard workdone               # this month, per day · project
  spendguard workdone --since 2026-06-01 --by week
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors

from ...capability_cli_parsing import add_registered_cli_argument
import argparse, datetime, os, subprocess
from collections import defaultdict

from ... import config

# repo path → project tag (the WHAT this work belongs to). Repos MUST be configured via config workdone.repos
# (mapping absolute repo paths → project tags); there are no machine-specific defaults.
DEFAULT_REPOS = {}


def _repos():
    try:
        m = (config.saas_config().get("workdone") or {}).get("repos")
    except Exception:
        m = None
    return {os.path.expanduser(k): v for k, v in (m or DEFAULT_REPOS).items()}


def _git_commits(repo, since):
    """[(day, subject)] for commits since `since` in `repo` (empty if not a repo / git missing)."""
    try:
        out = subprocess.run(["git", "-C", repo, "log", f"--since={since}", "--date=short", "--pretty=%cd|%s"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode != 0:
            return []
        rows = []
        for line in out.stdout.splitlines():
            if "|" in line:
                day, subj = line.split("|", 1)
                rows.append((day.strip(), subj.strip()))
        return rows
    except subprocess.TimeoutExpired:
        # DISTINCT from other errors: a 10s git-log timeout on a huge/hanging repo used to be swallowed as an
        # empty result with no indication. Surface it so "no commits" isn't silently mistaken for "none happened".
        import sys as _sys
        _sys.stderr.write(f"[workdone] git log timed out (>10s) for {repo} — commits omitted this run "
                          f"(large repo? narrow --since)\n")
        return []
    except Exception:
        return []


def _batch_intents(since):
    """{(day, project): {intent: count}} from the local call corpus — what LLM work actually ran each day."""
    from spendguard.store.call_corpus.call_corpus_accessors import resolve_normalize_ledger_time_bound as normalize_ledger_time_bound, resolve_bind_ledger_time_bound as bind_ledger_time_bound
    bound = normalize_ledger_time_bound(since, "since")
    out = defaultdict(lambda: defaultdict(int))
    try:
        from ... import conv
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
        bmap = conv.batch_project_map()       # AGENTIC: batch → its subconversation's classified project (no regex)
        with config.ledger_op('callio', _call_corpus_accessors.resolve__ensure_callio_schema) as ledger_read_handle:
            for day, intent, batch, n in ledger_read_handle.execute(
                "SELECT substr(ts,1,10) d, COALESCE(NULLIF(intent,''),'(unlabeled)'), COALESCE(batch,''), COUNT(*) "
                "FROM call_io WHERE ts >= ? GROUP BY d, intent, batch", (bind_ledger_time_bound(bound),)):
                proj = (bmap.get(batch, {}).get("project") or "")
                out[(day, proj)][intent] += n
    except Exception:
        pass
    return out


def build_workdone(since=None):
    """Per (day, project) work done; commit days retain legacy text ordering, identical for numbers and equivalent ISO-second strings."""
    from spendguard.store.call_corpus.call_corpus_accessors import resolve_normalize_ledger_time_bound as normalize_ledger_time_bound, resolve_bind_ledger_time_bound as bind_ledger_time_bound
    since = bind_ledger_time_bound(normalize_ledger_time_bound(since, "since")) or config.month_start_utc()
    by = defaultdict(lambda: {"commits": [], "intents": defaultdict(int)})
    for repo, proj in _repos().items():
        for day, subj in _git_commits(repo, since):
            if day >= since:
                by[(day, proj)]["commits"].append(subj[:160])
    for (day, proj), intents in _batch_intents(since).items():
        for intent, n in intents.items():
            by[(day, proj or "")]["intents"][intent] += n
    return [{"day": day, "project": proj, "commits": a["commits"], "n_commits": len(a["commits"]),
             "intents": dict(a["intents"]), "n_batch_calls": sum(a["intents"].values())}
            for (day, proj), a in sorted(by.items())]


def _period(day, by):
    if by == "week":
        d = datetime.date.fromisoformat(day)
        return (d - datetime.timedelta(days=d.weekday())).isoformat()   # Monday of that week
    if by == "month":
        return day[:7]
    return day


def rollup_workdone(since=None, by="day"):
    """Roll the per-day records up to day | week | month, per project."""
    agg = defaultdict(lambda: {"commits": [], "intents": defaultdict(int), "days": set()})
    for r in build_workdone(since):
        k = (_period(r["day"], by), r["project"])
        a = agg[k]
        a["commits"].extend(r["commits"])
        a["days"].add(r["day"])
        for i, n in r["intents"].items():
            a["intents"][i] += n
    out = []
    for (period, proj), a in sorted(agg.items()):
        out.append({"period": period, "project": proj, "active_days": len(a["days"]),
                    "n_commits": len(a["commits"]), "commits": a["commits"],
                    "n_batch_calls": sum(a["intents"].values()), "intents": dict(a["intents"])})
    return out


# ── TIER 2: the caged "what was accomplished" SUMMARY. A small LLM turns the local work signals (commit subjects +
# intent counts — content stays on-device) into 2-3 factual sentences per project. CAGED by caps.meta (intent
# spendguard:*), ESTIMATE-FIRST (default dry; --run to spend). Only the scrubbed SUMMARY is pushed, never the
# signals. The system prompt forbids secrets/paths/identities; the gate's denylist + the server re-validate.
_META = "spendguard"
_SUMMARY_SYS = ("You write a 2-3 sentence, factual, past-tense summary of what was ACCOMPLISHED on a software "
    "project this period, from work signals (commit subjects + LLM-task intents and counts). Describe the WORK and "
    "its outcome. ABSOLUTELY NO secrets, API keys, file paths, URLs, person names, emails, or other PII — describe "
    "what was built, not who or where. If the signals are thin, say so in one line. Output only the summary prose.")
_SUMMARY_OUT = 220


def _summary_prompt(project, commits, intents):
    """PURE: the per-project prompt from local work signals. Testable; no I/O."""
    top = sorted((intents or {}).items(), key=lambda x: -x[1])[:12]
    lines = [f"Project: {project}"]
    if commits:
        lines.append(f"Commit subjects ({len(commits)}):")
        lines += [f"- {str(c)[:160]}" for c in list(commits)[:30]]
    if top:
        lines.append("LLM task intents (intent × count): " + ", ".join(f"{k}×{v}" for k, v in top))
    lines.append("Summarize what was accomplished, 2-3 sentences.")
    return "\n".join(lines)


def _aggregate_by_project(since=None):
    """{project: {commits, intents}} for the period — the input to the summarizer (this month, all periods folded)."""
    by = {}
    for r in rollup_workdone(since=since, by="month"):
        p = r.get("project") or "(untagged)"
        e = by.setdefault(p, {"commits": [], "intents": {}})
        e["commits"].extend(r.get("commits") or [])
        for k, v in (r.get("intents") or {}).items():
            e["intents"][k] = e["intents"].get(k, 0) + v
    return {p: e for p, e in by.items() if e["commits"] or e["intents"]}


def _summaries_path():
    config.HOME.mkdir(parents=True, exist_ok=True)
    return config.HOME / "work_summaries.json"


def load_summaries():
    import json
    p = _summaries_path()
    try:
        if not p.exists():
            return {}
        with open(p) as _fh:                          # closed deterministically
            data = json.load(_fh)
        # a valid-but-non-object file (a list / scalar / null) is NOT a summaries map — callers immediately do
        # `.items()` on this, which would AttributeError. Return {} so a mis-shaped file reads as "no summaries".
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def summarize(since=None, run=False, model=None):
    """Generate (or estimate) the scrubbed per-project work summary. Estimate-first: default returns a zero-spend
    {projects, est_usd, model}; with run=True it makes the CAGED calls (gate → caps.meta), caches {project: summary}
    to ~/.spendguard/work_summaries.json, and returns {summarized, model}. push_workdone attaches the cache."""
    from ... import config, pricing
    model = model or config.advisor_model()
    byproj = _aggregate_by_project(since)
    prompts = {p: _summary_prompt(p, e["commits"], e["intents"]) for p, e in byproj.items()}
    est = round(sum(pricing.realtime_cost(model, len(pr) // 4 + 80, _SUMMARY_OUT) for pr in prompts.values()), 4)
    if not run:
        from ... import ui
        ui.estimate_only(action=f"summarize {len(prompts)} projects' work (caged · caps.meta)", cost=est)
        return {"projects": len(prompts), "est_usd": est, "model": model}
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    out = {}
    with _call_corpus_accessors.resolve_calls_context(intent=f"{_META}:worksummary"):
        for p, pr in prompts.items():
            r = _execution_accessors.resolve_call(model, pr, max_tokens=_SUMMARY_OUT, system=_SUMMARY_SYS)   # gate → meta cap
            txt = (r.get("text") or "").strip()
            if txt and not r.get("error"):
                out[p] = txt[:800]
    # These summaries were PAID FOR — an LLM generated them. A truncated write means paying again.
    config.update_json(_summaries_path(), lambda _d: out)
    return {"projects": len(prompts), "summarized": len(out), "model": model, "est_usd": est}


def cmd(argv=None):
    ap = argparse.ArgumentParser(prog="spendguard workdone")
    add_registered_cli_argument(ap, 'workdone/workdone.cmd/ap/--since')
    add_registered_cli_argument(ap, 'workdone/workdone.cmd/ap/--by')
    add_registered_cli_argument(ap, 'workdone/workdone.cmd/ap/--push')
    add_registered_cli_argument(ap, 'workdone/workdone.cmd/ap/--summarize')
    add_registered_cli_argument(ap, 'workdone/workdone.cmd/ap/--run')
    a = ap.parse_args(argv or [])
    if a.summarize:
        print("workdone summarize:", summarize(since=a.since, run=a.run))
        return 0
    if a.push:
        from ...egress import saas_accessors
        # push monthly periods regardless of the display --by, to match the dashboard's current-month view
        print("workdone push:", saas_accessors.resolve_push_workdone(since=a.since))
        return 0
    rows = rollup_workdone(since=a.since, by=a.by)
    print(f"WORK DONE — by {a.by}, per project (context for spend):")
    for r in rows:
        top = sorted(r["intents"].items(), key=lambda x: -x[1])[:3]
        intent_s = (" · LLM: " + ", ".join(f"{i}×{n}" for i, n in top)) if top else ""
        print(f"\n  {r['period']}  [{r['project'] or '?'}]  {r['n_commits']} commits, {r['active_days']} active day(s){intent_s}")
        for c in r["commits"][:8]:
            print(f"      • {c}")
        if r["n_commits"] > 8:
            print(f"      … +{r['n_commits'] - 8} more")
    return 0
