"""Two-hop delegation: classify on a $0 lane, then execute on a configured subscription plan.

This cannot reroute the hosting coding agent's own conversational turns. It hands a self-contained sub-task to a
different provider plan. Meaning (task kind and provider suitability) is decided by the classifier model; source
code contains no keyword router. Provider/model choices are derived from advisor.lane_models and lane_registry.
"""

from ...capability_cli_parsing import add_registered_cli_argument
import importlib
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from spendguard.platform import platform_accessors as _platform_accessors
from ... import config, guard, lane_balance, lane_registry, pricing, provider_tokens
from . import delegate_jobs as _delegate_job_contract
# The execution reasons are defined once, in delegate_jobs. The router keeps publishing them
# under its own name for existing readers; the `X as X` form marks each as a deliberate re-export.
from .delegate_jobs import (
    DELEGATE_EXECUTION_DEGRADED_TOOL_ENVELOPE,
    DELEGATE_EXECUTION_INVALID_RESULT as DELEGATE_EXECUTION_INVALID_RESULT,
    DELEGATE_EXECUTION_NO_RESULT as DELEGATE_EXECUTION_NO_RESULT,
    DELEGATE_EXECUTION_NOT_STARTED as DELEGATE_EXECUTION_NOT_STARTED,
    DELEGATE_EXECUTION_REFUSED as DELEGATE_EXECUTION_REFUSED,
    DELEGATE_TOOL_DEGRADED_MARKER, validate_delegate_execution_result,
)

CLASSIFY_INTENT = "spendguard:classify"
DEFAULT_DELEGATE_INTENT = "spendguard:delegate-task"
# An agentic repo delegation is a single-tenant, multi-step turn — far longer than a meta prompt — so it gets its own
# generous default deadline (operator-overridable via config `delegate.agentic_timeout_s`), NOT the warm lane's short
# meta default. A caller's explicit `timeout` still wins; this is only the floor when none was supplied, so a wedged
# codex turn is HARD-killed (the daemon recycled) at a known bound instead of stalling the next delegation forever.
AGENTIC_DELEGATE_TIMEOUT_S = 1800
# Fifteen seconds is comfortably above the measured warm-Codex turn (~5s), but remains well below common MCP
# client ceilings. Operators can tune it without source changes and it is clamped below the executor timeout.
DELEGATE_HANDOFF_DEFAULT_S = 15
DELEGATE_HANDOFF_POLL_DEFAULT_S = 0.1
DELEGATE_HANDOFF_AFTER_S = min(
    float(config._cfg_get("delegate", "handoff_after_s", DELEGATE_HANDOFF_DEFAULT_S) or DELEGATE_HANDOFF_DEFAULT_S),
    float(config._cfg_get("delegate", "agentic_timeout_s", AGENTIC_DELEGATE_TIMEOUT_S)
          or AGENTIC_DELEGATE_TIMEOUT_S))
DELEGATE_HANDOFF_POLL_S = float(config._cfg_get(
    "delegate", "handoff_poll_s", DELEGATE_HANDOFF_POLL_DEFAULT_S) or DELEGATE_HANDOFF_POLL_DEFAULT_S)
CODEX_AGENTIC_EVENTS_FILENAME = "codex-agentic-executions.jsonl"
CODEX_AGENTIC_EVENTS_SCHEMA_VERSION = 1
DELEGATE_ROUTE_CODEX = "codex"
DELEGATE_ROUTE_CLAUDE_SUBAGENT = "claude-subagent"
DELEGATE_ROUTE_LANE = "lane-route"
DELEGATE_ROUTE_MAIN_THREAD = "main-thread"
DELEGATE_CLASSIFIER_CACHE_FILENAME = "delegate-route-verdicts.json"
DELEGATE_CLASSIFIER_PLAN_VERSION = "delegate-route-v2"
DELEGATE_INCREMENTAL_SUBSCRIPTION_USD = 0.0
DELEGATE_MODEL_NOT_REPORTED = "not-reported"
DELEGATE_WORKER_REQUEST_FILENAME = "delegate-request.json"
DELEGATE_WORKER_MODULE = "spendguard.manage.token_operations.delegate_worker"
DELEGATE_UNGOVERNED_CODEX_FALLBACK = "raw `codex exec`"
DELEGATE_CONTEXT_BOUNDARY = {
    DELEGATE_ROUTE_CLAUDE_SUBAGENT: (
        "requires unsupplied state from the host's live conversation, or requires driving the Claude desktop "
        "application (ccd_* tools or its in-app browser pane); configured MCP servers available to the delegated "
        "Codex process do not require this route"
    ),
    DELEGATE_ROUTE_MAIN_THREAD: "requires interactive, decision-coupled, turn-by-turn work",
    DELEGATE_ROUTE_LANE: "is batchable independent one-shot comprehension",
    DELEGATE_ROUTE_CODEX: (
        "is a self-contained agentic task with all evidence and workspace supplied; this includes tasks using MCP "
        "servers configured for the delegated Codex process"
    ),
}
LEGACY_DELEGATE_KIND_ROUTES = {
    "oneshot": DELEGATE_ROUTE_LANE,
    "agentic": DELEGATE_ROUTE_CODEX,
    "needs_claude": DELEGATE_ROUTE_CLAUDE_SUBAGENT,
}


def _delegate_release_state_warning():
    """Describe tracked dirt/staleness in the spendguard checkout serving this delegate command."""
    status = _platform_accessors.resolve_release_status()
    tracked_dirty = _platform_accessors.resolve__tracked_dirty()
    if not tracked_dirty and not status.get("served_dirty") and not status.get("stale"):
        return None
    served = status.get("served") or {}
    green = status.get("green") or {}
    conditions = []
    if tracked_dirty or status.get("served_dirty"):
        conditions.append("uncommitted")
    if status.get("stale"):
        conditions.append("stale")
    served_label = served.get("describe") or served.get("short") or "unknown"
    green_label = green.get("short") or "unknown"
    return (f"⚠ delegate served from {'/'.join(conditions)} spendguard "
            f"({served_label} vs green {green_label}) — governed behavior may differ from the released build")


def _codex_governed_route_unavailable_message():
    return (f"spendguard governed Codex delegation route unavailable; the ungoverned alternative "
            f"{DELEGATE_UNGOVERNED_CODEX_FALLBACK} runs outside spendguard's gate and ledger, "
            "so cost attribution is lost")


def _delegate_result_selected_codex(result, requested_provider):
    classification = result.get("classification") or {}
    selected_plan = classification.get("provider")
    if selected_plan:
        spec = lane_registry.lane_spec(selected_plan)
        return bool(spec and spec.get("exec") == "codex_exec")
    resolved = _resolve_plan_name(requested_provider) if requested_provider != "auto" else None
    spec = lane_registry.lane_spec(resolved) if resolved else None
    return bool(spec and spec.get("exec") == "codex_exec")


def codex_agentic_events_path():
    """Observational execution log; relative configured paths resolve beneath spendguard HOME."""
    configured = config._cfg_get("delegate", "codex_agentic_events_path", None)
    path = Path(configured).expanduser() if configured else config.HOME / CODEX_AGENTIC_EVENTS_FILENAME
    return path if path.is_absolute() else config.HOME / path


def _invoke_recoverable_delegate(executor, *, plan, model, cwd):
    """Persist every route before its caller interprets the returned envelope."""
    from . import execution_journal
    execution_id = execution_journal.current_durable_execution_id()
    if execution_id is None:
        execution_id = execution_journal.begin_durable_execution(metadata={
            "plan": plan, "model": model, "cwd": os.fspath(cwd) if cwd else None,
            "ledger_path": os.fspath(codex_agentic_events_path()),
            "schema_version": CODEX_AGENTIC_EVENTS_SCHEMA_VERSION})
    try:
        with execution_journal.durable_execution_scope(execution_id):
            execution = executor()
            # Raw transport files are independent of this complete, structured envelope.
            execution_journal.persist_durable_execution_payload(
                execution_id, envelope=json.dumps(execution, ensure_ascii=False))
        failed = not isinstance(execution, dict) or bool(execution.get("error"))
        execution_journal.terminalize_durable_execution(execution_id, "failure" if failed else "success")
    except BaseException:
        execution_journal.terminalize_durable_execution(execution_id, "failure")
        raise
    if isinstance(execution, dict):
        execution = {**execution, "execution_id": execution_id}
    return execution

_CLASSIFY_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "route": {"type": "string", "enum": list(DELEGATE_CONTEXT_BOUNDARY)},
        "provider": {"type": ["string", "null"]},
        "self_contained": {"type": "boolean"},
        "why": {"type": "string"},
    },
    "required": ["route", "provider", "self_contained", "why"], "nonempty": ["why"],
}

_CLASSIFY_SYSTEM = (
    "Classify a task for safe offloading from the current Claude coding session. Return only the requested JSON. "
    "Apply the supplied route-boundary data. Choose provider only for codex or lane-route, from the supplied configured "
    "plan names. claude-subagent and main-thread have null provider. This is a semantic judgement, not keyword matching."
)


def delegate_route_fingerprint(task, files=None, provider="auto", exclude_plans=None, max_lines=None):
    """Content-address the complete classification plan and evidence."""
    payload = {"version": DELEGATE_CLASSIFIER_PLAN_VERSION, "task": task,
               "evidence": _whole_file_evidence(files), "provider": provider,
               "excluded_plans": sorted(exclude_plans or ()), "configured_plans": _configured_plan_models(),
               "boundary": DELEGATE_CONTEXT_BOUNDARY}
    if max_lines is not None:
        payload["result_max_lines"] = max_lines
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _delegate_classifier_cache_path():
    configured = config._cfg_get("delegate", "classifier_cache_path", None)
    path = Path(configured).expanduser() if configured else config.HOME / DELEGATE_CLASSIFIER_CACHE_FILENAME
    return path if path.is_absolute() else config.HOME / path


def _write_cached_delegate_verdict(fingerprint, verdict):
    path = _delegate_classifier_cache_path()
    config.update_json(path, lambda cached: {**cached, fingerprint: verdict},
                       reason="delegate classifier content-addressed verdict")


def _configured_plan_models():
    declared = config._cfg_get("advisor", "lane_models", {}) or {}
    return declared if isinstance(declared, dict) else {}


def _model_for_plan(plan, kind):
    # This is intentionally not lane_catalog.lane_model_for_tier: a plain-string delegation model serves both task
    # kinds, while the catalog resolver requires that string to be enrolled in advisor.tiers for the requested tier.
    declaration = _configured_plan_models().get(plan)
    if isinstance(declaration, dict):
        tier = "strong" if kind == "agentic" else "cheap"
        return declaration.get(tier) or next((v for v in declaration.values() if isinstance(v, str) and v), None)
    return declaration if isinstance(declaration, str) and declaration else None


def delegation_lanes_ready(route_kind="oneshot"):
    """Configured plans ready for exactly one delegation route kind.

    A one-shot delegates through ``lane_balance`` and therefore uses that lane's established reachability probe.
    An agentic task executes the provider module directly, so its readiness is the executor's own CLI/key
    availability plus its definitive auth status when it exposes one. In particular, Codex reuses
    ``codex_exec.available`` + ``codex_exec.auth_status``; a failed one-shot probe is irrelevant to that route.
    """
    if route_kind not in ("oneshot", "agentic"):
        raise ValueError(f"unsupported delegation route kind {route_kind!r}")
    configured = _configured_plan_models()
    ready = []
    if route_kind == "oneshot":
        from spendguard.platform import platform_accessors as _platform_accessors
        from ... import reliability
        status_by_lane = {row["lane"]: row for row in _platform_accessors.resolve_lanes_status()["lanes"]}
        health_down = {row["resource"] for row in reliability.health_reds() if row.get("kind") == "lane"}
        for plan in sorted(configured):
            row = status_by_lane.get(plan)
            if (row and row.get("auth") == "ok" and (row.get("cli") or not row.get("activate"))
                    and plan not in health_down):
                ready.append(plan)
    else:
        for plan in sorted(configured):
            spec = lane_registry.lane_spec(plan)
            if not spec or not spec.get("agentic"):
                continue
            module = importlib.import_module(f"spendguard.generate.execution.{spec.get('agentic_exec') or spec['exec']}")
            try:
                executor_available = bool(module.available())
                auth = (module.auth_status().get("authed") if hasattr(module, "auth_status") else
                        any(Path(path).exists() for path in spec["creds"]))
            except Exception:
                executor_available, auth = False, None
            if executor_available and auth is True:
                ready.append(plan)
    return {"ready": ready,
            "unavailable": sorted(set(configured) - set(ready)),
            "not_configured": sorted(set(lane_registry.all_lanes()) - set(configured))}


def delegation_doctor_line():
    """Render the doctor summary for two-hop delegation readiness."""
    oneshot = delegation_lanes_ready("oneshot")
    agentic = delegation_lanes_ready("agentic")
    oneshot_ready = ", ".join(oneshot["ready"]) or "none"
    agentic_ready = ", ".join(agentic["ready"]) or "none"
    not_configured = ", ".join(oneshot["not_configured"]) or "none"
    return (f"delegation ready: oneshot {oneshot_ready} ({len(oneshot['ready'])}) · "
            f"agentic {agentic_ready} ({len(agentic['ready'])}) · not configured: {not_configured}")


def _resolve_plan_name(requested):
    plans = _configured_plan_models()
    if requested in plans:
        return requested
    matches = [lane for lane in plans if lane.split("-", 1)[0] == requested]
    return matches[0] if len(matches) == 1 else None


def _whole_file_evidence(paths):
    parts = []
    for raw in paths or []:
        path = os.path.abspath(os.path.expanduser(raw))
        with open(path, encoding="utf-8", errors="replace") as source:
            parts.append(f"\nFILE {path}\n{source.read()}\nEND FILE {path}")
    return "".join(parts)


def classify_task(task, files=None, provider="auto", exclude_plans=None):
    """Agentically classify the WHOLE task and WHOLE attached files on an existing $0 lane."""
    import spendguard.manage.admission.admission_accessors as gate
    gate.resolve_require()                         # fail closed: even this plan-routed LLM call runs only in an enforcing process
    fingerprint = delegate_route_fingerprint(task, files=files, provider=provider, exclude_plans=exclude_plans)
    cached = config.read_json_cache_entry(_delegate_classifier_cache_path(), fingerprint)
    if cached is not None:
        return {**cached, "fingerprint": fingerprint, "decision_path": "model-cache"}
    plans = _configured_plan_models()
    if not plans:
        return {"error": "no configured plans (set advisor.lane_models)"}
    explicit = None if provider == "auto" else _resolve_plan_name(provider)
    if provider != "auto" and explicit is None:
        return {"error": f"provider {provider!r} is not a configured advisor.lane_models plan"}
    excluded = set(exclude_plans or ())
    menu = [explicit] if explicit else sorted(plan for plan in plans if plan not in excluded)
    if not menu:
        return {"error": "no eligible configured plans remain after exclusions"}
    evidence = _whole_file_evidence(files)
    if not explicit:                               # a named plan stays, and is refused with the numbers if it is too small
        from spendguard.generate.execution import lane_carries_prompt
        menu = [plan for plan in menu if any(
            lane_carries_prompt(plan, task + evidence, agentic=agentic) for agentic in (False, True))]
        if not menu:
            return {"error": f"no configured plan carries this task whole ({len((task + evidence).encode())} bytes)"}
    prompt = (f"TASK (complete):\n{task}\n{evidence}\n\n"
              f"ROUTE BOUNDARY DATA: {json.dumps(DELEGATE_CONTEXT_BOUNDARY, sort_keys=True)}\n"
              f"CONFIGURED PLAN NAMES: {json.dumps(menu)}\n"
              f"Provider is {'fixed to ' + explicit if explicit else 'for you to choose from that exact list'}. "
              "Return route, provider, self_contained, why.")
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    with _call_corpus_accessors.resolve_calls_gate_internal():
        response = lane_balance.delegate(prompt, system=_CLASSIFY_SYSTEM, intent=CLASSIFY_INTENT,
                                         schema=_CLASSIFY_SCHEMA)
    if response.get("error") or not response.get("text"):
        return {"error": response.get("error") or "classifier returned no result"}
    try:
        obj = json.loads(response["text"])
    except (TypeError, json.JSONDecodeError):
        return {"error": "classifier returned invalid JSON"}
    routes = set(_CLASSIFY_SCHEMA["properties"]["route"]["enum"])
    remote_route = obj.get("route") in (DELEGATE_ROUTE_CODEX, DELEGATE_ROUTE_LANE)
    valid_provider = obj.get("provider") in menu if remote_route else obj.get("provider") is None
    if (set(obj) != set(_CLASSIFY_SCHEMA["required"]) or obj.get("route") not in routes
            or not isinstance(obj.get("self_contained"), bool) or not isinstance(obj.get("why"), str)
            or not obj.get("why").strip() or not valid_provider):
        return {"error": "classifier result failed validation"}
    if explicit and obj["provider"] != explicit and remote_route:
        return {"error": "classifier changed the explicitly selected provider"}
    obj["classifier_lane"] = response.get("lane")
    obj["classifier_model"] = response.get("model")
    obj["kind"] = "oneshot" if obj["route"] == DELEGATE_ROUTE_LANE else "agentic"
    durable = dict(obj)
    _write_cached_delegate_verdict(fingerprint, durable)
    return {**durable, "fingerprint": fingerprint, "decision_path": "model"}


def _estimated_tokens(task, files, provider, model, intent):
    import spendguard.manage.admission.admission_accessors as bulkgate
    full = task + _whole_file_evidence(files)
    input_tokens = provider_tokens.count_text(full, provider=provider, model=model)
    measured = bulkgate.resolve_maxtokens(intent)
    output_tokens = measured.get("p99") or config._cfg_get("advisor", "route_est_out", None)
    if output_tokens is None:
        output_tokens = lane_balance.ROUTE_EST_OUT_DEFAULT
    return int(input_tokens), int(output_tokens), "measured p99" if measured.get("p99") else "config nominal"


def _measured_claude_overage_ratio():
    """Invoice overage $ / Claude plan est-value in the same invoiced months; None means insufficient evidence."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_delegate_overage_evidence as read_delegate_overage_evidence
    invoice_rows, value = read_delegate_overage_evidence()
    billed = sum(float(row["dollars"] or 0) for row in invoice_rows)
    return billed / float(value) if value and float(value) > 0 else None


def _estimate_route(task, files, classification, intent):
    plan = classification.get("provider")
    model = _model_for_plan(plan, classification["kind"])
    spec = lane_registry.lane_spec(plan)
    if not model or not spec:
        return {"error": f"configured plan {plan!r} has no runnable lane/model"}
    model, notice = lane_balance.resolve_delegate_served_model(spec["provider"], model, plan)
    if notice and notice.get("error"):
        return {"error": notice["error"], "model": model, "substitution_notice": notice}
    in_tok, out_tok, out_basis = _estimated_tokens(task, files, spec["provider"], model, intent)
    try:
        est_value, price_basis = pricing.estimated_model_token_cost(model, spec["provider"], in_tok, out_tok)
    except pricing.PriceUnknownError:
        est_value = None
        price_basis = "price not known: no priced current model of this kind in the catalogue; plan execution remains available"
    ratio = _measured_claude_overage_ratio()
    return {"plan": plan, "model": model, "substitution_notice": notice,
            "input_tokens": in_tok, "output_tokens": out_tok,
            "output_basis": out_basis, "price_basis": price_basis, "real_api_usd": 0.0, "est_value_usd": est_value,
            "saved_overage_usd": (est_value * ratio if ratio is not None and est_value is not None else None),
            "saved_overage_basis": "ledger counterfactual" if ratio is not None else "unavailable"}


# AUTHOR-IN-WORKTREE contract, baked into the delegate prompt so callers stop re-phrasing it and the provider's
# sandboxed agent stops BAILING on constraints it keeps hitting (measured: codex's sandbox cannot push and sometimes
# cannot even `git commit` — index.lock — and it refuses when told to use host-only hook-enabled Write/Edit tools).
# The contract: the delegated agent only WRITES FILES in cwd; the AUTHED CALLER owns all of git. Advisory (a prompt
# instruction, not a sandbox boundary) — but the caller owns git regardless, and the returned changed-file set
# captures the edits either way, so a model that ignores it cannot break the caller's commit flow.
_WORKTREE_AUTHOR_CONSTRAINTS = (
    "\n\n---\nEXECUTION CONSTRAINTS (your sandbox):\n"
    "- Write source by EDITING FILES DIRECTLY in the working directory. Do NOT use shell heredocs/redirects/tee to write files.\n"
    "- Do NOT run git (no add/commit/push), do NOT open a PR, do NOT touch the git index. The HOST owns version control and\n"
    "  will stage, commit and push your file changes through its own commit gate after reviewing them.\n"
    "- Host write-time hooks (honestreview and similar) are NOT available in your sandbox and are NOT required — the host\n"
    "  reviews your changes via its commit gate. Do NOT bail or refuse for lack of hook-enabled tools; just edit the files.\n"
    "- Make ONLY the file changes the task requires, confined to this working directory.\n"
    "- Use configured capabilities for code/content/review/spend evidence by any sanctioned configured interface; an\n"
    "  equivalent interface is not a fallback or degradation. Only when a required capability is unavailable by every\n"
    f"  configured means AND that blocks completion, report {DELEGATE_TOOL_DEGRADED_MARKER}: <tool>: <exact error>.\n"
)


def _delegate_result_line_limit(max_lines=None):
    """Resolve the caller's answer budget, then the configured default."""
    return _delegate_job_contract.resolve_delegate_result_line_limit(max_lines)


def _delegate_worktree_author_constraints(max_lines):
    return (_WORKTREE_AUTHOR_CONSTRAINTS
            + f"- Return no more than {max_lines} lines: verdict/result, file:line evidence, and unknowns.\n")


def _worktree_state(cwd):
    """(head_sha, {dirty-or-untracked paths}) for the git worktree at `cwd`, captured BEFORE a delegation so the
    changed-file set after can attribute ONLY the agent's edits (subtracting pre-existing dirt). (None, set()) when
    cwd is not a git worktree or git is unavailable — the caller then gets changed_files=None, never a wrong set.
    $0, read-only; never raises."""
    import subprocess

    def _git(*a):
        return subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True, timeout=30)

    try:
        head = _git("rev-parse", "HEAD")
        status = _git("status", "--porcelain")
        if status.returncode != 0:
            return None, set()
        dirty = set()
        for line in status.stdout.splitlines():
            if len(line) < 4:
                continue
            path = line[3:]
            if " -> " in path:                            # a rename reports "old -> new"; attribute the new path
                path = path.split(" -> ", 1)[1]
            dirty.add(path)
        return (head.stdout.strip() if head.returncode == 0 else None), dirty
    except Exception:
        return None, set()


def _worktree_changed_files(cwd, before_dirty):
    """The paths the delegation CHANGED in `cwd`: the worktree's dirty/untracked set now, minus the set captured
    before the run (so pre-existing local edits are never mis-attributed to the agent). None when cwd is not a git
    worktree. A file that was ALREADY dirty and then further edited is not re-reported — an under-attribution the
    caller sees in its own `git status`, never an over-claim. $0, read-only."""
    head_after, after_dirty = _worktree_state(cwd)
    if head_after is None and not after_dirty:
        return None
    return sorted(p for p in after_dirty if p not in before_dirty)


def _persist_delegate_workspace_metadata(metadata, execution_id):
    from .delegate_worktrees import write_delegate_worktree_details
    from . import execution_journal
    if execution_id:
        write_delegate_worktree_details(
            execution_journal.durable_execution_payload_paths(execution_id)["envelope"], metadata)


def _configured_delegate_worktree_retention_seconds(default_retention_s):
    return float(config._cfg_get("delegate", "worktree_retention_s", default_retention_s)
                 or default_retention_s)


def _run_isolated_agentic_provider(executor, cwd):
    from .delegate_worktrees import (
        DELEGATE_WORKTREE_DEFAULT_RETENTION_S,
        DELEGATE_WORKTREE_DIRECTORY,
        run_isolated_delegate,
    )
    from . import execution_journal
    execution_id = execution_journal.current_durable_execution_id()
    return run_isolated_delegate(executor, cwd, worktree_root=config._cfg_get("delegate", "worktree_root", None)
        or config.HOME / DELEGATE_WORKTREE_DIRECTORY,
        metadata_writer=lambda metadata: _persist_delegate_workspace_metadata(metadata, execution_id),
        retention_s=_configured_delegate_worktree_retention_seconds(DELEGATE_WORKTREE_DEFAULT_RETENTION_S))


def _schedule_terminal_delegate_workspace_reclaim(execution):
    from .delegate_worktrees import DELEGATE_WORKTREE_DEFAULT_RETENTION_S, schedule_delegate_worktree_reclaim
    from . import execution_journal
    execution_id = execution.get("execution_id") or execution_journal.current_durable_execution_id()
    def persist_terminal_delegate_envelope(payload):
        if execution_id:
            execution_journal.persist_durable_execution_payload(execution_id, envelope=json.dumps(payload, ensure_ascii=False))
    schedule_delegate_worktree_reclaim(execution,
        metadata_writer=lambda metadata: _persist_delegate_workspace_metadata(metadata, execution_id),
        envelope_writer=persist_terminal_delegate_envelope,
        retention_s=_configured_delegate_worktree_retention_seconds(DELEGATE_WORKTREE_DEFAULT_RETENTION_S))


def _route_agentic(plan, prompt, model, timeout, cwd, warm=False, max_lines=None):
    """Run a self-contained AGENTIC subtask in a trusted workspace, using workspace-write where supported.

    This is not the one-shot verdict/classification path: use
    ``adapters.call(..., reasoning="best-value", intent=...)`` for that (see README.md's routing cheat-sheet).
    Codex uses its default-on warm daemon; >75s is cold ``codex exec``, not the measured ~5s warm lane turn."""
    if cwd is None:
        return {"error": "agentic workspace-write delegation requires cwd (the explicit target repo path)"}
    if not os.path.isabs(os.path.expanduser(os.fspath(cwd))):
        return {"error": "agentic workspace-write delegation requires cwd to be an absolute target repo path"}
    spec = lane_registry.lane_spec(plan)
    if not spec:
        return {"error": f"unknown configured plan {plan!r}"}
    if not spec.get("agentic"):
        return {"error": f"configured plan {plan!r} has no agentic executor"}
    module = importlib.import_module(f"spendguard.generate.execution.{spec.get('agentic_exec') or spec['exec']}")
    kwargs = {"model": model, "cwd": cwd}
    if timeout is not None:
        kwargs["timeout"] = timeout
    if spec["exec"] == "codex_exec":
        kwargs["sandbox"] = None if warm else config.CODEX_WORKSPACE_WRITE_SANDBOX_MODE
        kwargs["cwd"] = cwd
        # Honor an explicit caller timeout; otherwise give the agentic turn its generous config'd budget rather than
        # the warm lane's short meta default. Pool checkout makes this worker exclusive, so recycling a wedged
        # child cannot interrupt another delegation on a sibling worker.
        if timeout is None:
            kwargs["timeout"] = float(config._cfg_get("delegate", "agentic_timeout_s", AGENTIC_DELEGATE_TIMEOUT_S)
                                      or AGENTIC_DELEGATE_TIMEOUT_S)
        kwargs["recycle_on_timeout"] = config.codex_daemon_admission_settings()["recycle_on_timeout"]
        kwargs["delegate_context"] = not warm
        prompt = prompt + _delegate_worktree_author_constraints(_delegate_result_line_limit(max_lines))
    else:
        kwargs["agentic"] = True
        if timeout is None:
            kwargs["timeout"] = float(config._cfg_get("delegate", "agentic_timeout_s", AGENTIC_DELEGATE_TIMEOUT_S)
                                      or AGENTIC_DELEGATE_TIMEOUT_S)
        prompt = prompt + _delegate_worktree_author_constraints(_delegate_result_line_limit(max_lines))
    def invoke_isolated_provider(workspace):
        from . import token_operations_accessors as lane_dispatch
        started = time.monotonic()
        lane_dispatch.resolve_acquire_explicit_lane(plan, kwargs["timeout"])
        try:
            remaining = kwargs["timeout"] - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError("agentic lane admission exhausted its deadline")
            return module.run_prompt(prompt, **{**kwargs, "cwd": workspace, "timeout": remaining})
        finally:
            lane_dispatch.resolve_release_explicit_lane(plan)
    return _invoke_recoverable_delegate(lambda: _run_isolated_agentic_provider(invoke_isolated_provider, cwd),
                                        plan=plan, model=model, cwd=cwd)


def _served_delegate_model_value(execution, estimate, provider, input_tokens, output_tokens):
    """Name the model that ran and value its tokens, as (model, value, basis note).

    An executor that reports its model does so as ``served_model``; None there means its CLI did not name one.
    """
    requested_model = estimate["model"]
    served_model = execution.get("served_model", execution.get("model", requested_model))
    note = ""
    if served_model != requested_model:
        note = f"; requested {requested_model}, which the executor did not run"
    model = served_model or requested_model
    try:
        value, basis = pricing.estimated_model_token_cost(model, provider, input_tokens, output_tokens)
    except pricing.PriceUnknownError:
        value, basis = None, estimate.get("price_basis") or "price not known"
    if basis:
        note += f"; {basis}"
    return served_model or DELEGATE_MODEL_NOT_REPORTED, float(value) if value is not None else None, note


def _assemble_delegate_execution_result(execution, *, result, classification, estimate, intent, changed_files,
                                        max_lines=None):
    """Validate one execution and assemble the established inline delegate result shape."""
    max_lines = _delegate_result_line_limit(max_lines)
    result = {**result, "max_lines": max_lines, **_delegate_executed_model_disclosure(execution, estimate, result)}
    rejection = validate_delegate_execution_result(
        execution, classification=classification, estimate=estimate)
    if rejection:
        return {**result, "status": "error", "execution": execution, "changed_files": changed_files, **rejection}
    degraded_signal_lines, degraded_tool_payloads = _delegate_job_contract.extract_delegate_degraded_tool_lines(
        execution.get("text") or "")
    actual_in = int(execution.get("in_tok") or estimate["input_tokens"])
    actual_out = int(execution.get("out_tok") or estimate["output_tokens"])
    spec = lane_registry.lane_spec(estimate["plan"])
    served_model, actual_value, model_note = _served_delegate_model_value(
        execution, estimate, spec["provider"], actual_in, actual_out)
    actual_api = float(execution.get("cost") or 0)
    # Mandatory terminal success-accounting for an already-COMPLETED delegation. The ENTIRE ledger-touching
    # region here — READING the measured overage ratio (a ledger query) and WRITING the decision/saving — must
    # run under a FRESH persistence budget. By the time a minutes-long delegation reaches here, the serving
    # surface's cancellable request-lifetime ledger_request_scope may be long past its absolute 5s deadline: the
    # broker (_serve_one) and pool now span the call, but the MCP do_POST scope (mcp_server.py) and any
    # abandoned peer do not. Under that expired ambient scope the overage-evidence READ would raise
    # LedgerQueryDeadline before the booking is even reached, failing a job whose work already landed. The
    # persistence scope replaces the expired ambient scope with a fresh, uncancellable bounded budget — the
    # exact mandatory-charge-recovery case ledger_evidence_persistence_scope exists for (ledger_read.py).
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_evidence_persistence_scope as ledger_evidence_persistence_scope
    with ledger_evidence_persistence_scope():
        ratio = _measured_claude_overage_ratio()
        avoided = actual_value * ratio if ratio is not None and actual_value is not None else None
        guard.record_decision(intent=intent, requested_model="claude-overage", chosen_model=served_model,
                              counterfactual_usd=avoided or 0, actual_usd=actual_api,
                              saved_usd=max(0, (avoided or 0) - actual_api),
                              basis="delegate", why=classification["why"])
        guard.record_saving("delegate", max(0, (avoided or 0) - actual_api))
    if classification["kind"] == "oneshot":
        est_value_basis = "lane-measured tokens"
    else:
        path = "cold execution" if execution.get("transport") else "warm daemon" if execution.get("turn") else "execution path unknown"
        est_value_basis = f"token estimate ({path}); reconcile plan value via `spendguard codex sync`"
    receipt = {"plan": estimate["plan"], "model": served_model, "real_api_usd": actual_api,
               "subscription_usd": DELEGATE_INCREMENTAL_SUBSCRIPTION_USD,
               "est_value_usd": actual_value, "saved_overage_usd": avoided,
               "saved_overage_basis": "ledger counterfactual" if ratio is not None else "unavailable",
               "est_value_basis": est_value_basis + model_note}
    if execution.get("sandbox_policy") is not None:
        receipt["sandbox"] = execution.get("sandbox")
        receipt["sandbox_policy"] = execution["sandbox_policy"]
        receipt["sandbox_divergence"] = execution.get("sandbox_divergence")
    completed_result = {**result, "status": "executed", "execution": execution,
                        "receipt": receipt, "changed_files": changed_files}
    _schedule_terminal_delegate_workspace_reclaim(execution)
    if degraded_signal_lines:
        completed_result["warnings"] = [{"reason": DELEGATE_EXECUTION_DEGRADED_TOOL_ENVELOPE,
                                          "signals": degraded_signal_lines,
                                          "degraded_tools": degraded_tool_payloads}]
    return completed_result


def _delegate_executed_model_disclosure(execution, estimate, result):
    """Replace a planned substitution claim with the executor's reported identity."""
    notice = result.get("substitution_notice")
    if not notice:
        return {}
    served = execution.get("served_model", execution.get("model")) or DELEGATE_MODEL_NOT_REPORTED
    return {"substitution_notice": {**notice, "model_used": served,
            "planned_model": estimate["model"],
            "execution_basis": "model reported by executor" if served != DELEGATE_MODEL_NOT_REPORTED else
            "executor did not report the model; actual model is unknown"}}


def _run_delegate_job_to_completion(job_id, plan, prompt, model, timeout, cwd, dirty_before, *,
                                    result, classification, estimate, intent, warm=False, max_lines=None):
    """Run and durably settle a detached delegate using only executor-owned state."""
    from . import delegate_jobs, execution_journal
    execution = None
    try:
        execution_id = delegate_jobs.read_delegate_job(job_id)["execution_id"]
        with execution_journal.durable_execution_scope(execution_id):
            execution = (_route_agentic(plan, prompt, model, timeout, cwd, warm=True, max_lines=max_lines) if warm else
                         _route_agentic(plan, prompt, model, timeout, cwd, max_lines=max_lines))
        completed = _assemble_delegate_execution_result(
            execution, result=result, classification=classification, estimate=estimate, intent=intent,
            changed_files=(execution.get("worktree", {}).get("changed_files")
                           if isinstance(execution, dict) else None), max_lines=max_lines)
        terminal_state = "done" if completed.get("status") == "executed" else "failed"
        if terminal_state == "failed" and isinstance(execution, dict):
            _schedule_terminal_delegate_workspace_reclaim(execution)
        delegate_jobs.finish_delegate_job(
            job_id, state=terminal_state, result_payload=completed,
            terminal_reason=None if terminal_state == "done" else completed.get("reason"),
            error=None if terminal_state == "done" else completed.get("why"))
    except execution_journal.DurableExecutionPersistenceError:
        raise
    except Exception as exc:
        reason = "delegate-executor-timeout" if isinstance(exc, TimeoutError) else "delegate-executor-exception"
        failed_result = {**result, "status": "error", "reason": reason, "why": str(exc)}
        if isinstance(execution, dict):
            failed_result["execution"] = execution
            _schedule_terminal_delegate_workspace_reclaim(execution)
        delegate_jobs.finish_delegate_job(job_id, state="failed", result_payload=failed_result,
                                          terminal_reason=reason, error=str(exc))


def start_delegate_job(task, files=None, intent=None, provider="auto", cwd=None, timeout=None,
                       detached=False, warm=False, max_lines=None):
    """Prepare a governed job and start its host thread or independent CLI worker."""
    from . import delegate_jobs
    intent = intent or DEFAULT_DELEGATE_INTENT
    max_lines = _delegate_result_line_limit(max_lines)
    prepared = delegate_task(task, files=files, intent=intent, provider=provider, execute=False, cwd=cwd,
                             max_lines=max_lines)
    classification = prepared.get("classification") or {}
    if prepared.get("status") != "estimate" or classification.get("kind") != "agentic":
        return prepared
    estimate = prepared["estimate"]
    dirty_before = _worktree_state(cwd)[1]
    fingerprint = delegate_route_fingerprint(task, files=files, provider=provider, max_lines=max_lines)
    job_id = delegate_jobs.create_delegate_job(
        kind=classification["kind"], task_fingerprint=fingerprint, cwd=cwd,
        provider=estimate["plan"], intent=intent, dirty_before=dirty_before, model=estimate["model"],
        max_lines=max_lines)
    worker_args = (job_id, estimate["plan"], task + _whole_file_evidence(files), estimate["model"], timeout, cwd,
                   sorted(dirty_before))
    worker_kwargs = {"result": prepared, "classification": classification, "estimate": estimate,
                     "intent": intent, "max_lines": max_lines}
    if warm:
        worker_kwargs["warm"] = True
    if detached:
        try:
            _launch_detached_delegate_worker(job_id, worker_args, worker_kwargs)
        except DetachedDelegateWorkerAdoptionPending as error:
            config.warn_once(f"[spendguard] detached worker adoption pending for {job_id}: {error}")
        except Exception as error:
            delegate_jobs.finish_delegate_job(job_id, state="failed", terminal_reason="delegate-worker-start-failed",
                                              error=str(error))
            raise
        return {"job_id": job_id, "state": "running"}
    import contextvars
    worker = threading.Thread(
        target=contextvars.copy_context().run,
        args=(_run_delegate_job_to_completion, *worker_args),
        kwargs=worker_kwargs,
        name=f"spendguard-delegate-{job_id}", daemon=True)
    worker.start()
    return {"job_id": job_id, "state": "running"}


class DetachedDelegateWorkerAdoptionPending(Exception):
    """Spawn succeeded, so launch failure cannot settle the live worker's row."""


def _launch_detached_delegate_worker(job_id, worker_args, worker_kwargs):
    """Give the established executor an independent lifetime and durable transport."""
    from . import delegate_jobs, execution_journal
    execution_id = delegate_jobs.read_delegate_job(job_id)["execution_id"]
    paths = execution_journal.durable_execution_payload_paths(execution_id)
    request_path = paths["envelope"].parent / DELEGATE_WORKER_REQUEST_FILENAME
    config.update_json(request_path, lambda previous: {"args": worker_args, "kwargs": worker_kwargs},
                       reason="persist governed detached delegate request", required=True)
    environment = os.environ.copy()
    environment["SPENDGUARD_HOME"] = os.fspath(config.HOME)
    source_root = os.fspath(Path(__file__).resolve().parents[3])
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, (source_root, environment.get("PYTHONPATH"))))
    # The launcher exits after the handoff; the journal that adopts the worker stays its owner for the reaper.
    owning_journal = {"state_path": os.fspath(paths["envelope"].parent / execution_journal.EXECUTION_STATE_FILENAME),
                      "terminal_states": list(execution_journal.EXECUTION_TERMINAL_STATES)}
    worker = None
    try:
        with execution_journal.locked_durable_execution_worker_handoff(execution_id) as handoff_fd:
            with paths["stderr"].open("ab") as diagnostics:
                from .process_group_reaper import spawn_recorded_lane_process
                worker = spawn_recorded_lane_process(
                    [sys.executable, "-m", DELEGATE_WORKER_MODULE, os.fspath(request_path)],
                    lane=DELEGATE_WORKER_MODULE, kind="agent", owning_journal=owning_journal,
                    env=environment, stdin=subprocess.DEVNULL, stdout=diagnostics,
                    stderr=diagnostics, start_new_session=True, close_fds=True, pass_fds=(handoff_fd,))
            execution_journal.adopt_durable_execution_owner(execution_id, pid=worker.pid)
    except Exception as error:
        if worker is not None:
            raise DetachedDelegateWorkerAdoptionPending(str(error)) from error
        raise


def wait_for_delegate_job_handoff(job_id):
    """Wait only through the configured inline window, then return result or a durable handle."""
    from . import delegate_jobs
    deadline = time.monotonic() + DELEGATE_HANDOFF_AFTER_S
    while time.monotonic() < deadline:
        status = delegate_jobs.read_delegate_job(job_id)
        if status.get("state") in delegate_jobs.DELEGATE_JOB_TERMINAL_STATES:
            return delegate_jobs.read_delegate_job_result(job_id)
        time.sleep(min(DELEGATE_HANDOFF_POLL_S, max(0, deadline - time.monotonic())))
    return {"state": "running", "status": "running", "job_id": job_id,
            "collect_with": f"spendguard delegate --collect {job_id}",
            "note": "agentic run exceeds the inline window; it is still running detached — collect by job_id."}


def delegate_task(task, files=None, intent=None, provider="auto", execute=False, timeout=None, cwd=None, warm=False,
                  max_lines=None):
    """Classify, estimate, and optionally execute one self-contained AGENTIC workspace-write subtask.

    Default is zero-execution dry-run; execution requires a trusted absolute ``cwd`` and has a 1,800-second default
    agentic budget. For a one-shot classification, gate, or doctrine verdict, instead use
    ``adapters.call(..., reasoning="best-value", intent=...)`` or ``spendguard ask``. Codex is ~5s warm; >75s is
    cold ``codex exec`` only. See README.md's routing cheat-sheet."""
    max_lines = _delegate_result_line_limit(max_lines)
    intent = intent or DEFAULT_DELEGATE_INTENT
    resolved_provider = None if provider == "auto" else _resolve_plan_name(provider)
    classification = classify_task(task, files=files, provider=(resolved_provider or provider))
    if classification.get("error"):
        return {"status": "error", "classification": classification}
    route = classification.get("route") or LEGACY_DELEGATE_KIND_ROUTES.get(classification.get("kind"))
    if route in (DELEGATE_ROUTE_CLAUDE_SUBAGENT, DELEGATE_ROUTE_MAIN_THREAD) or not classification["self_contained"]:
        defect = route == DELEGATE_ROUTE_CLAUDE_SUBAGENT
        return {"status": "refused", "classification": classification, "why": classification["why"],
                "reason": "delegate_brief_not_self_contained" if defect else "delegate_requires_main_thread",
                "brief_defect": defect}
    readiness = delegation_lanes_ready(classification["kind"])
    ready = readiness["ready"]
    if classification.get("provider") not in ready:
        alternatives = ", ".join(ready)
        return {"status": "refused", "classification": classification,
                "why": f"classifier selected unavailable plan {classification.get('provider')!r}; "
                       f"ready alternatives: {alternatives}",
                "ready_alternatives": ready}
    estimate = _estimate_route(task, files, classification, intent)
    if estimate.get("error"):
        return {"status": "error", "classification": classification, "estimate": estimate,
                "substitution_notice": estimate.get("substitution_notice")}
    result = {"status": "estimate", "classification": classification, "estimate": estimate,
              "substitution_notice": estimate.get("substitution_notice"),
              "max_lines": max_lines}
    if not execute:
        return result
    if classification["kind"] == "agentic" and cwd is None:
        return {**result, "status": "refused",
                "why": "agentic workspace-write delegation requires cwd; pass the explicit target repo path"}
    if classification["kind"] == "agentic" and not os.path.isabs(os.path.expanduser(os.fspath(cwd))):
        return {**result, "status": "refused",
                "why": "agentic workspace-write delegation requires cwd to be an absolute target repo path"}
    cap = config.intent_cap(intent)
    if cap is not None and estimate["real_api_usd"] > float(cap):
        return {**result, "status": "refused", "why": f"estimated real API cost exceeds intent cap for {intent}"}
    prompt = task + _whole_file_evidence(files)
    changed_files = None
    if classification["kind"] == "oneshot":
        execution = _invoke_recoverable_delegate(
            lambda: lane_balance.delegate(prompt, lanes=[estimate["plan"]], intent=intent),
            plan=estimate["plan"], model=estimate["model"], cwd=cwd)
    else:
        _dirty_before = _worktree_state(cwd)[1]            # pre-existing dirt, so changed_files is ONLY the agent's edits
        execution = (_route_agentic(estimate["plan"], prompt, estimate["model"], timeout, cwd,
                                    warm=True, max_lines=max_lines)
                     if warm else _route_agentic(estimate["plan"], prompt, estimate["model"], timeout, cwd,
                                                 max_lines=max_lines))
        changed_files = (execution.get("worktree", {}).get("changed_files")
                         if isinstance(execution, dict) else None)
    return _assemble_delegate_execution_result(
        execution, result=result, classification=classification, estimate=estimate, intent=intent,
        changed_files=changed_files, max_lines=max_lines)


def _execute_delegate_cli_request(args, files):
    """Select inline estimation, one-shot execution, or durable agentic handoff."""
    classification = {}
    if args.yes and not args.estimate:
        classification = classify_task(args.task, files=files, provider=args.provider)
        if classification.get("kind") == "agentic":
            started = start_delegate_job(args.task, files=files, intent=args.intent, provider=args.provider,
                                         cwd=args.cwd, timeout=args.timeout, warm=args.warm, detached=True,
                                         max_lines=args.max_lines)
            result = (wait_for_delegate_job_handoff(started["job_id"])
                      if started.get("state") == "running" else started)
        else:
            result = delegate_task(args.task, files=files, intent=args.intent, provider=args.provider,
                                   execute=True, timeout=args.timeout, cwd=args.cwd, warm=args.warm,
                                   max_lines=args.max_lines)
    else:
        result = delegate_task(args.task, files=files, intent=args.intent, provider=args.provider,
                               execute=False, timeout=args.timeout, cwd=args.cwd, warm=args.warm,
                               max_lines=args.max_lines)
    return result, classification


def _delegate_executed_model_line(receipt, estimate):
    """Name the executor's actual identity before its answer, retaining a changed plan."""
    planned = estimate.get("model")
    actual = receipt.get("model") or DELEGATE_MODEL_NOT_REPORTED
    suffix = f" (planned {planned})" if planned and planned != actual else ""
    return f"model: {actual}{suffix}"


def _print_delegate_execution_identity(result, estimate, release_warning, diagnostic_stream):
    """Publish actual execution identity before ancillary release diagnostics."""
    if result["status"] == "executed":
        print(_delegate_executed_model_line(result["receipt"], estimate), file=diagnostic_stream)
    if release_warning:
        print(release_warning, file=diagnostic_stream)


def delegate_cli(argv=None):
    import argparse
    from spendguard.platform import platform_accessors as _platform_accessors
    _platform_accessors.resolve_register_consumer(role=_platform_accessors.CONSUMER_ROLE_EPHEMERAL)
    parser = argparse.ArgumentParser(
        prog="spendguard delegate",
        description="Offload one SELF-CONTAINED AGENTIC workspace-write subtask to another configured provider plan. "
                    "Dry-run is the default: classify + estimate only, with est $ saved vs Claude overage.",
        epilog=("examples:\n"
                "  spendguard delegate 'fix and test this module' --provider codex --files src/app.py --yes\n"
                "  spendguard delegate 'repair these docs' --intent docs-repair --cwd /trusted/repo --yes\n\n"
                "For a one-shot classification/gate/doctrine verdict, use `spendguard ask` or\n"
                "adapters.call(..., reasoning='best-value', intent=...). Name an intent, not a guessed model id;\n"
                "see README.md's routing cheat-sheet. Codex is ~5s warm; >75s is cold `codex exec` only."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    add_registered_cli_argument(parser, 'delegate/delegate_router.delegate_cli/parser/task')
    add_registered_cli_argument(parser, 'delegate/delegate_router.delegate_cli/parser/--files')
    add_registered_cli_argument(parser, 'delegate/delegate_router.delegate_cli/parser/--intent')
    add_registered_cli_argument(parser, 'delegate/delegate_router.delegate_cli/parser/--provider')
    add_registered_cli_argument(parser, 'delegate/delegate_router.delegate_cli/parser/--estimate')
    add_registered_cli_argument(parser, 'delegate/delegate_router.delegate_cli/parser/--yes')
    add_registered_cli_argument(parser, 'delegate/delegate_router.delegate_cli/parser/--warm')
    add_registered_cli_argument(parser, 'delegate/delegate_router.delegate_cli/parser/--wait')
    add_registered_cli_argument(parser, 'delegate/delegate_router.delegate_cli/parser/--timeout-s', type=float)
    add_registered_cli_argument(parser, 'delegate/delegate_router.delegate_cli/parser/--mixed-stream')
    add_registered_cli_argument(parser, 'delegate/delegate_router.delegate_cli/parser/--timeout', type=float)
    add_registered_cli_argument(parser, 'delegate/delegate_router.delegate_cli/parser/--cwd', default=os.getcwd())
    parser.add_argument("--max-lines", type=int, default=_delegate_result_line_limit(),
                        help="maximum answer lines (default: delegate.result_max_lines setting)")
    maintenance = parser.add_argument_group("delegate-job lifecycle maintenance")
    maintenance.add_argument("--jobs-reap", action="store_true",
                             help="plan stale running-job reclamation")
    maintenance.add_argument("--jobs-retention", action="store_true",
                             help="plan terminal payload archival")
    maintenance.add_argument("--jobs-execute", action="store_true",
                             help="apply the selected lifecycle maintenance; default is dry-run")
    maintenance.add_argument("--json", action="store_true", help="emit lifecycle report as JSON")
    lookup = parser.add_mutually_exclusive_group()
    add_registered_cli_argument(lookup, 'delegate/delegate_router.delegate_cli/lookup/--collect')
    add_registered_cli_argument(lookup, 'delegate/delegate_router.delegate_cli/lookup/--status')
    add_registered_cli_argument(lookup, 'delegate/delegate_router.delegate_cli/lookup/--recover')
    add_registered_cli_argument(lookup, 'delegate/delegate_router.delegate_cli/lookup/--cancel')
    add_registered_cli_argument(lookup, 'delegate/delegate_router.delegate_cli/lookup/--kill')
    args = parser.parse_args(argv)
    diagnostic_stream = sys.stdout if args.mixed_stream else sys.stderr
    if args.jobs_reap or args.jobs_retention:
        from .delegate_jobs import maintain_delegate_job_lifecycle
        report = maintain_delegate_job_lifecycle(
            execute=args.jobs_execute, reap_running=args.jobs_reap, retain_payloads=args.jobs_retention)
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(f"delegate-job lifecycle ({report['mode']}): "
                  f"reclaimed={len(report['reclaimed'])}, archived={len(report['archived'])}, "
                  f"reclaimable_bytes={report['reclaimable_payload_bytes']}, vacuum={report['vacuum']}")
            for error in report["errors"]:
                print(f"  error: {error}", file=sys.stderr)
        return 1 if report["errors"] else 0
    if args.timeout_s is not None and not args.wait:
        parser.error('--timeout-s requires --wait')
    if args.wait and not args.collect:
        parser.error('--wait requires --collect JOB_ID')
    if args.cancel or args.kill:
        from . import delegate_jobs
        result = delegate_jobs.cancel_delegate_job(args.cancel or args.kill, force=bool(args.kill))
        print(json.dumps(result, indent=2, sort_keys=True))
        return 2 if result.get('error') else 0
    if args.recover:
        from .execution_journal import recover_durable_execution
        print(json.dumps(recover_durable_execution(args.recover), indent=2, sort_keys=True))
        return 0
    if args.collect or args.status:
        from . import delegate_jobs
        result = (delegate_jobs.wait_for_delegate_job(args.collect, timeout=args.timeout_s) if args.collect and args.wait
                  else delegate_jobs.read_delegate_job_result(args.collect) if args.collect
                  else delegate_jobs.read_delegate_job(args.status))
        print(json.dumps(result, indent=2, sort_keys=True))
        return 2 if isinstance(result, dict) and result.get("error") else 0
    if not args.task:
        parser.error("task is required unless --collect, --status, --recover or --cancel/--kill is supplied")
    release_warning = _delegate_release_state_warning()
    files = [p for p in (args.files or "").split(",") if p]
    result, classification = _execute_delegate_cli_request(args, files)
    classification = result.get("classification") or classification
    estimate = result.get("estimate") or {}
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["status"] in ("estimate", "executed", "running") else 2
    _print_delegate_execution_identity(result, estimate, release_warning, diagnostic_stream)
    if result["status"] != "executed":
        print(f"classification: {classification.get('kind', 'error')}"
              f"{(' → ' + str(classification.get('provider'))) if classification.get('provider') else ''}"
              f" — {classification.get('why') or classification.get('error', '')}", file=diagnostic_stream)
    if result["status"] == "estimate" and estimate and not estimate.get("error"):
        saved = (f"~${estimate['saved_overage_usd']:.4f}" if estimate.get("saved_overage_usd") is not None
                 else "unavailable (no measured ledger rate)")
        value = f"${estimate['est_value_usd']:.4f}" if estimate.get("est_value_usd") is not None else "not known"
        basis = f" ({estimate['price_basis']})" if estimate.get("price_basis") else ""
        print(f"route: {estimate['plan']} ({estimate['model']})  ::  real API $0.0000  ::  "
              f"est-value {value} on plan{basis}  ::  saved {saved} vs Claude overage", file=diagnostic_stream)
    if result["status"] == "executed":
        receipt = result["receipt"]
        print(result["execution"]["text"])
        receipt = result["receipt"]
        saved = (f"~${receipt['saved_overage_usd']:.4f}" if receipt["saved_overage_usd"] is not None
                 else "unavailable")
        real_total = receipt["real_api_usd"] + receipt["subscription_usd"]
        value = f"${receipt['est_value_usd']:.4f}" if receipt.get("est_value_usd") is not None else "not known"
        print(f"Real ${real_total:.4f} = ${receipt['real_api_usd']:.4f} codex API/overage + "
              f"${receipt['subscription_usd']:.4f} Subscription ({receipt['plan']})  ::  "
              f"Est sub value {value}  ::  Saved vs Anthropic-overage {saved}", file=diagnostic_stream)
    elif result["status"] in ("refused", "error"):
        execution = result.get("execution")
        execution_error = execution.get("error") if isinstance(execution, dict) else None
        reason = result.get("reason")
        detail = (result.get("why") or execution_error or estimate.get("error") or classification.get("error")
                  or "delegation failed without a result")
        print(f"delegate {result['status']}: {reason + ': ' if reason else ''}{detail}", file=diagnostic_stream)
        if _delegate_result_selected_codex(result, args.provider):
            print(_codex_governed_route_unavailable_message(), file=diagnostic_stream)
    elif result["status"] == "running":
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] in ("estimate", "executed", "running") else 2


from . import token_operations_accessors as _token_operations_accessors

_token_operations_accessors.set_codex_agentic_events_path_resolver(codex_agentic_events_path)
_token_operations_accessors.set_CODEX_AGENTIC_EVENTS_SCHEMA_VERSION_resolver(
    lambda: CODEX_AGENTIC_EVENTS_SCHEMA_VERSION)
