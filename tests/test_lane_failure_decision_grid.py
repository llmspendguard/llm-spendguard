"""Observe five lane-failure cells through the real call path."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-failure-decision-grid-", enabled=__name__ == "__main__")
import contextlib
import functools
import importlib
import math
import os
import socket
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from collections import Counter
from datetime import datetime, timedelta, timezone

from spendguard.manage import token_operations
from spendguard.manage.token_operations import lane_recovery
from lane_failure_home_fixture import isolate_lane_failure_home


LANE_GRID_LANE = "lane-grid-fixture"
LANE_GRID_MAX_TOKENS = 128
LANE_GRID_FAILURE = {"error": "lane-grid fixture failure"}
LANE_GRID_MODEL = "openai:lane-grid-fixture"
LANE_GRID_PROMPT = "lane-grid fixture prompt"
LANE_GRID_SUBSTITUTE = "lane-grid-served-fixture"
LANE_GRID_TIER_SUBSTITUTE = "lane-grid-tier-fixture"
LANE_GRID_ALTERNATE = "lane-grid-alternate-fixture"
LANE_GRID_ALTERNATE_LANE = "lane-grid-alternate-lane"
LANE_GRID_INTENT = "lane-grid-intent"
LANE_GRID_EXECUTOR_MODULE = "lane_grid_executor_fixture"
LANE_GRID_ANSWER = "lane-grid answer"
LANE_GRID_BASE = "lane-grid-base-fixture"
LANE_GRID_IMAGE = {"data_uri": "data:image/png;base64,", "media_type": "image/png", "b64": "",
                   "w": None, "h": None}
LANE_GRID_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
LANE_GRID_TEMPERATURE = 0.5
LANE_GRID_QUOTA_RETRY_AFTER_S = 1.0
LANE_GRID_QUOTA_CAP = 1.0
LANE_GRID_QUOTA_OVER_COST = 2.0
LANE_GRID_INVALID_SHAPE = "lane-grid invalid JSON"
LANE_GRID_TRANSIENT_STATUS = 429
LANE_GRID_CUT_PROMPT_TOKENS = 1
LANE_GRID_SMALL_ROUTE_LIMIT = (1, "fixture route limit")
LANE_GRID_NO_ROUTE_LIMIT = (None, "not measured")
LANE_GRID_TRANSIENT_ERROR = "connection reset"
LANE_GRID_INVALID_RECOVERY_ATTEMPTS = -1
LANE_GRID_PROACTIVE_REASON = "fixture confirmed alternative"
LANE_GRID_ZERO_WAIT = 0
LANE_GRID_PACED_DISPATCHES = 6


class LaneFixtureExternalIOError(RuntimeError):
    """A fixture attempted an external operation that cannot be simulated."""


def add_lane_delays_in_order(delays):
    """Add delays sequentially across interpreters with distinct sum rounding."""
    return functools.reduce(lambda total, delay: total + delay, delays, 0)


@contextlib.contextmanager
def lane_failure_forbid_external_io(cell=None):
    """Refuse external operations and report attempts swallowed by the call path."""
    attempts = []

    def reject_lane_fixture_attempt(kind, details):
        attempts.append(f"lane fixture forbids {kind}; cell={cell!r}; {details}; stack=\n"
                        + "".join(traceback.format_stack()[:-1]))
        raise LaneFixtureExternalIOError(attempts[-1])

    def reject_socket_creation(*args, **kwargs):
        family = kwargs.get("family", args[0] if args else socket.AF_INET)
        reject_lane_fixture_attempt("socket", f"family={family!r}; target=None; args={args!r}; kwargs={kwargs!r}")

    def reject_lane_socketpair(*args, **kwargs):
        family = kwargs.get("family", args[0] if args else socket.AF_UNIX)
        reject_lane_fixture_attempt("socket", f"operation=socketpair; family={family!r}; target=None; "
                                    f"args={args!r}; kwargs={kwargs!r}")

    def reject_socket_connection(*args, **kwargs):
        target = kwargs.get("address", args[0] if args else None)
        reject_lane_fixture_attempt("socket", f"family=unknown; target={target!r}; args={args!r}; kwargs={kwargs!r}")

    def reject_lane_address_lookup(host, port, *args, **kwargs):
        family = kwargs.get("family", args[0] if args else socket.AF_UNSPEC)
        reject_lane_fixture_attempt("socket", f"operation=getaddrinfo; family={family!r}; target={(host, port)!r}")

    def reject_socket_method(operation):
        def reject_lane_socket_method(instance, *args, **kwargs):
            target = kwargs.get("address", args[-1] if args else None)
            reject_lane_fixture_attempt("socket", f"operation={operation}; family={instance.family!r}; "
                                        f"target={target!r}; args={args!r}; kwargs={kwargs!r}")
        return reject_lane_socket_method

    def reject_process_operation(operation):
        def reject_lane_process_start(*args, **kwargs):
            if operation.startswith("spawnv"):
                argv = args[2] if len(args) > 2 else kwargs.get("argv")
            elif operation.startswith("execv") or operation.startswith("posix_spawn"):
                argv = args[1] if len(args) > 1 else kwargs.get("argv")
            elif operation.startswith("spawnl"):
                argv = args[2:]
            elif operation.startswith("execl"):
                argv = args[1:]
            else:
                argv = kwargs.get("args", args[0] if args else None)
            reject_lane_fixture_attempt("process", f"operation={operation}; argv={argv!r}; "
                                        f"args={args!r}; kwargs={kwargs!r}")
        return reject_lane_process_start

    with contextlib.ExitStack() as stack:
        for name in ("connect", "connect_ex", "sendto", "sendmsg"):
            if hasattr(socket.socket, name):
                stack.enter_context(patch.object(socket.socket, name, reject_socket_method(name)))
        stack.enter_context(patch.object(socket, "socket", reject_socket_creation))
        stack.enter_context(patch.object(socket, "create_connection", reject_socket_connection))
        stack.enter_context(patch.object(socket, "getaddrinfo", reject_lane_address_lookup))
        stack.enter_context(patch.object(socket, "socketpair", reject_lane_socketpair))
        stack.enter_context(patch.object(subprocess, "Popen", reject_process_operation("Popen")))
        for name in ("system", "popen", "fork", "forkpty", "posix_spawn", "posix_spawnp",
                     "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe",
                     "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe"):
            if hasattr(os, name):
                stack.enter_context(patch.object(os, name, reject_process_operation(name)))
        try:
            yield
        finally:
            if attempts:
                raise LaneFixtureExternalIOError("\n".join(attempts))


def identify_lane_failure_cell(function):
    @functools.wraps(function)
    def run_identified_lane_failure_cell(*args, **kwargs):
        with lane_failure_forbid_external_io(cell={"args": args, "kwargs": kwargs}):
            return function(*args, **kwargs)
    return run_identified_lane_failure_cell


@patch.dict(os.environ, {}, clear=True)
@isolate_lane_failure_home()
@identify_lane_failure_cell
def observe_lane_failure_cell(*, marked=False, pinned=False, refuse_billed=False, ledger_fails=False,
                              allow_metered=False, failure="generic", auth="yes", cooling=False,
                              choice=None, no_metered_fallback=None, allow_metered_fallback=None,
                              measurement=False, metered_only=False, guarded_entry=False, base_fallback=False,
                              generation_knobs=False, images=False, schema=False, metered_failure=False, evidence=None,
                              lane_too_big=False, intent_present=False, ready_alternate=False, executor="ambient",
                              quota_evidence="unmeasured", auth_over_quota=False, lane_call_alerts=False,
                              substitute_failure=False, caller_intent=False, tier_declared=False,
                              prior_announcement=False, invalid_recovery=False, avoid_lane=False,
                              proactive_substitute=False, lane_cooling=False,
                              queue_deadline="default", caller_timeout=None, retry_backoff="default", raised_error=None,
                              executor_result=None, changing_errors=None, auth_causes_by_lane=None, include_call_records=False,
                              include_metered_dispatch_count=False):
    """Drive a single call and record transport, policy, scheduling and persistence effects."""
    from lane_failure_queue_fixture import observe_failure_queue
    from lane_failure_history_fixture import install_lane_failure_history
    from spendguard.generate.execution import adapters, vendor_call, lane_health
    from spendguard import models
    from spendguard.analyze.treasury import lane_quota_cost
    from spendguard.analyze.cost_estimation import provider_tokens
    from spendguard.manage.admission.spend_refusal_error import SpendGateRefused
    from spendguard.analyze import measurement as measurement_recording
    from spendguard.analyze.measurement import guard as guard_recording
    from spendguard.store.call_corpus import content_retention
    from spendguard.manage.admission import admission_accessors, bulkgate
    from spendguard.manage.routing import lane_balance
    from spendguard.manage.token_operations import dispatch as dispatch_control
    from spendguard.manage.token_operations import storm_route
    from spendguard.analyze.measurement import reliability
    from spendguard.analyze.measurement import lane_servability
    from spendguard.store.call_corpus import call_corpus_accessors

    dispatches, alerts, events, decisions, rows, metered, backoff = [], [], [], [], [], [], []
    classifications = []
    def advance_lane_retry_clock(delay):
        queue.advance(delay)
        backoff.append(delay)

    original_once = adapters._call_once
    original_recovery_setting = lane_recovery.recovery_setting

    def fixture_recovery_setting(key, default):
        if key == "queue_deadline_s" and queue_deadline != "default":
            return LANE_GRID_ZERO_WAIT if queue_deadline == "zero" else queue_deadline
        if key == "backoff_s" and retry_backoff == "zero":
            return LANE_GRID_ZERO_WAIT
        return original_recovery_setting(key, default)

    def fixture_alert_config(section, name, default=None):
        if (section, name) == ("advisor", "lane_call_alerts"):
            return "on" if lane_call_alerts else "off"
        if (section, name) == ("routing", "avoid_claude_lane"):
            return avoid_lane
        if invalid_recovery and (section, name) == ("lane_recovery", "attempts"):
            return LANE_GRID_INVALID_RECOVERY_ATTEMPTS
        if caller_timeout is not None and (section, name) == ("advisor", "bulk_deadline_ceiling_s"):
            return max(caller_timeout, default or 0)       # a stated deadline is limited by this setting alone
        return default

    def record_auth_down(lane, command):
        if ledger_fails:
            raise OSError("ledger fixture write failed")
        rows.append("lane_health")
    if choice is not None:
        pinned = choice == "pinned"
    if no_metered_fallback is not None:
        refuse_billed = no_metered_fallback
    if allow_metered_fallback is not None:
        allow_metered = allow_metered_fallback

    class CellExecutor:
        @staticmethod
        def run_prompt(prompt, **kwargs):
            dispatches.append(kwargs["model"])
            if executor_result is not None:
                return executor_result()
            if changing_errors:
                return {"error": changing_errors[min(len(dispatches) - 1, len(changing_errors) - 1)]}
            if raised_error is not None:
                raise RuntimeError(raised_error)
            if kwargs["model"] in (LANE_GRID_SUBSTITUTE, LANE_GRID_TIER_SUBSTITUTE, LANE_GRID_BASE, LANE_GRID_ALTERNATE):
                return dict(LANE_GRID_FAILURE) if substitute_failure else {"text": LANE_GRID_ANSWER}
            if failure == "success":
                return {"text": LANE_GRID_ANSWER}
            if failure == "empty":
                return {"text": ""}
            if failure == "shape":
                return {"text": LANE_GRID_INVALID_SHAPE}
            if failure == "quota":
                return {**LANE_GRID_FAILURE, "retry_after_s": LANE_GRID_QUOTA_RETRY_AFTER_S}
            if failure == "prompt_cut":
                return {"text": LANE_GRID_ANSWER, "in_tok": LANE_GRID_CUT_PROMPT_TOKENS, "in_tok_basis": "reported"}
            if failure == "http_transient":
                return {**LANE_GRID_FAILURE, "status_code": LANE_GRID_TRANSIENT_STATUS}
            if failure == "transient_error":
                return {"error": LANE_GRID_TRANSIENT_ERROR, "transport_error": True}
            if failure == "deliberate_stop":
                raise SpendGateRefused("lane-grid deliberate refusal")
            if failure == "timeout":
                raise TimeoutError("lane-grid timeout")
            if failure == "auth":
                return {**LANE_GRID_FAILURE, "status_code": 401, "error_code": "authentication_error"}
            if failure == "rejected":
                return {**LANE_GRID_FAILURE, "status_code": 400, "error_code": "model_not_found"}
            return dict(LANE_GRID_FAILURE)

    if isinstance(queue_deadline, (int, float)):
        CellExecutor.TIMEOUT_S = caller_timeout if caller_timeout is not None else queue_deadline

    original_import_module = importlib.import_module

    def import_fixture_lane_executor(name, package=None):
        if name == f".{LANE_GRID_EXECUTOR_MODULE}" and package == adapters.__package__:
            return CellExecutor
        return original_import_module(name, package)

    selected_executor = {"ambient": None, "pool": "pool", "lane": LANE_GRID_LANE,
                         "other_lane": LANE_GRID_ALTERNATE_LANE, "api": "api"}[executor]

    def record_decision(**kwargs):
        if ledger_fails:
            raise OSError("ledger fixture write failed")
        decisions.append(kwargs)
        rows.append("decisions")

    def record_best_effort_decision(**kwargs):
        if not ledger_fails:
            decisions.append(kwargs)
            rows.append("decisions")

    class MeteredBoundaryReached(Exception):
        pass

    def intercept_metered_key(key):
        raise MeteredBoundaryReached

    def record_once(*args, **kwargs):
        try:
            if not kwargs.get("_skip_lane"):
                return original_once(*args, **kwargs)
        except MeteredBoundaryReached:
            pass
        metered.append(args[0])
        return {"provider": "openai", "model": args[0].split(":", 1)[-1],
                "text": None if metered_failure else LANE_GRID_ANSWER, "cost": 0,
                "error": "lane-grid metered failure" if metered_failure else None}

    def fixture_storm_route(model, *args, **kwargs):
        adapters._execution_accessors.resolve_provider_for(model)
        return record_once(model, _skip_lane=True)

    learned_limits = {}

    def fixture_learned_limit(vendor, **values):
        learned_limits.setdefault(vendor, {}).update({key: value for key, value in values.items()
                                                    if key in ("conn", "rpm", "tpm") and value})

    def record_lane_grid_content(*args, **kwargs):
        if content_retention.content_retention_enabled() and not ledger_fails:
            rows.append("call_content")

    def record_event(proof, rung, **facts):
        events.append(rung)
        if rung == "classified":
            classifications.append(facts["classification"])
        proof.events.append({"kind": "lane_recovery", "rung": rung, **facts})

    raw = LANE_GRID_MODEL.split(":", 1)[1]
    now = datetime.now(timezone.utc)
    older = (now - timedelta(seconds=1)).isoformat()
    newer = now.isoformat()
    history_state = evidence or ("marked" if marked else "none")
    histories = {
        "none": {},
        "marked": {},
        # Three prior rejections, then a success, then one later rejection.
        "served_then_rejected": {"ok": 1, "fail": 4, "last_ok": older, "last_fail": newer,
                                 "by_outcome": {"structured_model_unavailable": 4, "ok": 1}},
        "rejected_then_served": {"ok": 1, "fail": 1, "last_ok": newer, "last_fail": older},
        "stale_mark_new_success": {"ok": 1, "fail": 1, "last_ok": newer, "last_fail": older},
        "active_mark_new_success": {"ok": 1, "fail": 1, "last_ok": newer, "last_fail": older},
    }
    if history_state not in histories:
        raise ValueError(f"unknown lane history: {history_state}")
    marked_history = history_state in {"marked", "stale_mark_new_success",
                                       "active_mark_new_success"}
    mark_ttl = lane_servability._int_cfg(
        "mark_ttl_hours", lane_servability._LANE_MARK_TTL_HOURS_DEFAULT, "SPENDGUARD_LANE_MARK_TTL_HOURS")
    expired = (now - timedelta(hours=max(mark_ttl, 0) + 1)).isoformat()
    mark_time = expired if history_state == "stale_mark_new_success" else (
        older if history_state == "active_mark_new_success" else newer)
    marks = {raw: mark_time} if marked_history else {}
    available = choice == "substitute_available" or (choice is None and marked)
    write_error = OSError("ledger fixture write failed") if ledger_fails else None
    outcomes = {raw: histories[history_state]} if histories[history_state] else {}
    result, caught = None, None
    quota_cost = {"unknown": LANE_GRID_QUOTA_CAP, "within": 0.0, "over": LANE_GRID_QUOTA_OVER_COST,
                  "no_cap": LANE_GRID_QUOTA_OVER_COST}
    def fixture_measured_cost(intent):
        if quota_evidence == "unmeasured":
            return {}
        return {lane: {"tokens_per_call": quota_cost[quota_evidence], "basis": "measured", "samples": 1}
                for lane in (LANE_GRID_LANE, LANE_GRID_ALTERNATE_LANE)}

    def fixture_quota_headroom(**kwargs):
        return [{"lane": lane, "known": quota_evidence != "unknown", "remaining_pct": 100.0}
                for lane in (LANE_GRID_LANE, LANE_GRID_ALTERNATE_LANE)]

    def fixture_quota_economics(*, headroom_rows):
        cap = None if quota_evidence == "no_cap" else LANE_GRID_QUOTA_CAP
        return [{"lane": row["lane"], "binding": {"cap": cap}} for row in headroom_rows]

    announcement_throttle = lane_health._LaneAnnounceThrottle()
    if prior_announcement:
        announcement_throttle.take(LANE_GRID_LANE)
    served_ids = {LANE_GRID_SUBSTITUTE, LANE_GRID_TIER_SUBSTITUTE} if available else set()
    with (observe_failure_queue(write_error) as queue, contextlib.ExitStack() as stack):
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        history = stack.enter_context(install_lane_failure_history(
            lane=LANE_GRID_LANE, mark_times=marks,
            served_ids=served_ids, tiers={"strong": LANE_GRID_TIER_SUBSTITUTE} if tier_declared else {},
            recent_outcomes=outcomes, alltime_outcomes=outcomes, write_error=write_error,
            alternate_lane=LANE_GRID_ALTERNATE_LANE))
        for target, attribute, value in (
            (lane_quota_cost, "measured_lane_token_cost", fixture_measured_cost),
            (lane_quota_cost._platform_accessors, "resolve_lane_headroom", fixture_quota_headroom),
            (lane_quota_cost.lane_economics, "economics", fixture_quota_economics),
            (lane_quota_cost.lane_economics, "measured_lane_caps", lambda lane: []),
            (lane_quota_cost, "anthropic_lane_names", lambda: {LANE_GRID_LANE}),
            (adapters, "_start_consumer_registration", lambda: None),
            (adapters, "_route_through_queue_enabled", lambda: False),
            # Keep metered-only cells on the fixture transport, not a background Batch API worker.
            (storm_route, "route", fixture_storm_route),
            (adapters, "_MAXTOK_WARN_LEDGER", set()),
            (adapters, "_SUBST_WARN_LEDGER", set()),
            (adapters, "_lane_echoed", set()),
            (adapters._resolve_guard, "on", False), (adapters._sub_guard, "on", False),
            (vendor_call, "served_substitute", lambda vendor, requested, **kwargs: (requested, None)),
            (vendor_call, "served_check", lambda *a, **k: "unknown"),
            (adapters, "_executor", lambda: "pool"),
            (adapters, "_lane_cooling", lambda *a: lane_cooling),
            (importlib, "import_module", import_fixture_lane_executor),
            (adapters, "_lane_too_big", lambda *a: lane_too_big),
            (adapters, "_lane_model_cooling", lambda *a: cooling),
            (adapters, "_authoritative_lane_auth_status", lambda lane: {"authed": {"yes": True, "no": False,
                "unknown": None}[auth], "causes": (auth_causes_by_lane or {}).get(lane, [])}),
            (adapters.config, "_cfg_get", fixture_alert_config),
            (lane_recovery, "recovery_setting", fixture_recovery_setting),
            (token_operations, "cool_until", lambda *a: LANE_GRID_ZERO_WAIT),
            (lane_health, "_lane_announce", announcement_throttle),
            (lane_health, "print", lambda *a, **k: alerts.append(a)),
            (reliability, "note_lane_auth_down", record_auth_down),
            (reliability, "lane_login_hint", lambda lane: ""),
            (adapters, "_lane_note_ok", lambda *a: None),
            (adapters, "_lane_cool", lambda *a, **k: None),
            (adapters, "_learn_from_fallback", lambda *a, **k: "down"),
            (adapters, "_lane_chatter", lambda *a: None),
            # The tokenizer's vocabulary is a file outside the fixture; one token per character keeps the check real.
            (provider_tokens, "count_text_with_tokenizer", lambda text, provider=None, model=None: len(text)),
            (lane_health.resource_state, "set_size_ceiling", lambda *a: None),
            # No cell depends on the argument space of the machine it runs on.
            (lane_health, "_argument_space_limit", lambda *a: None),
            (lane_health, "lane_message_limit", lambda lane: LANE_GRID_SMALL_ROUTE_LIMIT
                if failure == "prompt_over_limit" else LANE_GRID_NO_ROUTE_LIMIT),
            (adapters, "_call_once", record_once),
            (content_retention, "enqueue_governed_call_content", record_lane_grid_content),
            (bulkgate, "_rt_window", {}), (bulkgate, "_rt_warned", {}),
            (dispatch_control, "_LEARNED", SimpleNamespace(
                for_vendor=lambda vendor: learned_limits.get(vendor, {}), learn=fixture_learned_limit,
                _path=dispatch_control._LearnedLimits()._path)),
            (dispatch_control._GOV, "_conn_wake", lambda vendor: None),
            (adapters, "_generation_config_defaults",
             lambda: {"temperature": LANE_GRID_TEMPERATURE} if generation_knobs else {}),
            (adapters, "provider_base_model", lambda provider: LANE_GRID_BASE),
            (adapters.config, "api_key", intercept_metered_key),
            (lane_recovery.LaneRecoveryProof, "recovery_event", record_event),
            (lane_recovery.LaneRecoveryProof, "authorize_metered_recovery", lambda *a: None),
            (lane_recovery.LaneRecoveryProof, "assert_metered_recovery", lambda *a: None),
            (measurement_recording, "record_decision", record_decision),
            (guard_recording, "record_decision", record_best_effort_decision),
            (lane_balance, "quality_equivalent_free_substitutes",
             lambda *a, **k: [f"openai:{LANE_GRID_SUBSTITUTE}"] if pinned or choice == "substitute_available" else []),
            (lane_balance, "route_decision", lambda *a, **k: (
                (f"openai:{LANE_GRID_SUBSTITUTE}", LANE_GRID_PROACTIVE_REASON)
                if proactive_substitute else (None, ""))),
            (models, "effort_for", lambda *a: None),
            (admission_accessors, "resolve__ready", lambda *a: True),
            (admission_accessors, "resolve_decide", lambda *a, **k: {"action": "allow"}),
            (dispatch_control, "admit", lambda *a, **k: SimpleNamespace(
                ok=True, held=True, shed=False, release=lambda: None)),
            # The fake admission succeeds, so recovery must observe a held slot.
            (dispatch_control, "holding", lambda: True),
            # Executor probes in this grid run inside the same simulated lane admission.
            (dispatch_control, "holding_explicit_lane", lambda lane: True),
            (dispatch_control, "suspend_current_admission", lambda: object()),
            (dispatch_control, "reacquire_suspended_admission", lambda *a: True),
            (admission_accessors, "resolve__best_ready_alt_lane",
             lambda *a, **k: (LANE_GRID_ALTERNATE_LANE, f"anthropic:{LANE_GRID_ALTERNATE}")
             if ready_alternate else None),
            (reliability, "health_reds", lambda: []),
        ):
            stack.enter_context(patch.object(target, attribute, value, create=True))
        stack.enter_context(patch.dict(adapters._LANES, {"openai": (LANE_GRID_LANE, LANE_GRID_EXECUTOR_MODULE),
                                                        "anthropic": (LANE_GRID_ALTERNATE_LANE,
                                                                      LANE_GRID_EXECUTOR_MODULE)}))
        stack.enter_context(patch.object(adapters, "time", SimpleNamespace(
            **(vars(adapters.time) | {"monotonic": queue.monotonic, "sleep": advance_lane_retry_clock}))))
        stack.enter_context(patch.object(lane_recovery, "time", SimpleNamespace(sleep=advance_lane_retry_clock,
                                                         monotonic=queue.monotonic)))
        stack.enter_context(patch.object(lane_recovery, "random", SimpleNamespace(uniform=lambda *a: 0.0)))
        stack.enter_context(patch.object(call_corpus_accessors._local, "ctx",
                                         {"intent": LANE_GRID_INTENT} if intent_present else {}, create=True))
        try:
            result = adapters.call(LANE_GRID_MODEL, LANE_GRID_PROMPT, max_tokens=LANE_GRID_MAX_TOKENS,
                                   timeout_s=(caller_timeout if caller_timeout is not None else
                                              queue_deadline if isinstance(queue_deadline, (int, float)) else None),
                                   _no_guard=not guarded_entry, _route=True, no_substitution=pinned,
                                   no_metered_fallback=refuse_billed, allow_metered_fallback=allow_metered,
                                   measurement=measurement, metered_only=metered_only, base_fallback=base_fallback,
                                   executor=selected_executor, auth_over_quota=auth_over_quota,
                                   intent=LANE_GRID_INTENT if caller_intent else None,
                                   images=[LANE_GRID_IMAGE] if images else None,
                                   schema=LANE_GRID_SCHEMA if schema is True or schema == "strict" else None)
        except Exception as error:
            caught = error
    rows.extend("calls" for row in history.calls)
    return {**({"causes": getattr(caught, "causes", []) if caught else []}
               if auth_causes_by_lane is not None else {}),
            **({"metered_dispatch_count": len(metered)} if include_metered_dispatch_count else {}),
            **({"call_records": history.calls} if include_call_records else {}),
            **({"caller_fix": getattr(caught, "fix", None) if caught else None} if include_call_records else {}),
            "type": type(caught).__name__ if caught else type(result).__name__,
            "reason": (getattr(caught, "reason", None) or str(caught)) if caught else result.get("error"),
            "recorded_reason": decisions[-1]["why"] if decisions else None,
            "models": sorted(set(dispatches)), "dispatches": len(dispatches), "backoff": add_lane_delays_in_order(backoff),
            "poll_sleep": add_lane_delays_in_order(queue.sleeps), "alert": bool(alerts), "ladder": "shed" in events,
            "classifications": classifications,
            "metered": bool(metered), "metered_models": sorted(set(metered)),
            "queue_rows": sum(event[0] == "open" for event in queue.queue_events),
            "substitution": (result.get("model")
                      if result and (result.get("resolved_from") or result.get("substituted_from")) else None),
            "rows": dict(Counter(rows)), "ledger_exception": type(caught).__name__ if ledger_fails and caught else None}


def test_lane_failure_five_observed_cells(selected=None):
    expected_reason = (f"lane: {LANE_GRID_LANE}; miss:unknown; error: {LANE_GRID_FAILURE['error']}; "
                       "fix: run: spendguard reliability --run --remediate")
    raw = LANE_GRID_MODEL.split(":", 1)[1]
    refusal = {"type": "LaneUnavailableRefusal", "reason": "miss:unknown",
               "recorded_reason": expected_reason, "models": [raw], "dispatches": LANE_GRID_PACED_DISPATCHES,
               "backoff": 1.2, "poll_sleep": 15.0, "alert": False, "ladder": True,
               "classifications": ["ambiguous", "ambiguous"],
               "metered": False, "metered_models": [], "queue_rows": 1, "substitution": None,
               "rows": {"decisions": 1, "calls": LANE_GRID_PACED_DISPATCHES},
               "ledger_exception": None}
    cases = {
        "authenticated fallback": ({"allow_metered": True}, {
            **refusal, "type": "CallResult", "reason": None, "metered": True,
            "metered_models": [LANE_GRID_MODEL], "rows": {"decisions": 1, "calls": LANE_GRID_PACED_DISPATCHES}}),
        "unmarked pinned": ({"pinned": True, "refuse_billed": True}, refusal),
        "marked substitute": ({"marked": True}, {
            **refusal, "type": "CallResult", "reason": None, "recorded_reason": None,
            "models": [LANE_GRID_SUBSTITUTE], "dispatches": 1, "backoff": 0, "poll_sleep": 0,
            "classifications": ["ok"],
            "ladder": False, "queue_rows": 0, "substitution": LANE_GRID_SUBSTITUTE, "rows": {"calls": 1}}),
        "refuse billed": ({"refuse_billed": True}, refusal),
        "ledger failure": ({"marked": True, "pinned": True, "refuse_billed": True,
                            "ledger_fails": True}, {
            **refusal, "type": "OSError", "reason": "ledger fixture write failed", "recorded_reason": None, "models": [],
            "dispatches": 0, "backoff": 0, "poll_sleep": 0, "ladder": False, "rows": {}, "queue_rows": 0,
            "classifications": [],
            "ledger_exception": "OSError"}),
    }
    for name, (inputs, expected) in cases.items():
        if selected is not None and selected != name:
            continue
        actual = observe_lane_failure_cell(**inputs)
        assert math.isclose(actual["poll_sleep"], expected["poll_sleep"])
        actual["poll_sleep"] = expected["poll_sleep"]
        assert actual == expected, (name, {key: (expected[key], actual[key]) for key in expected
                                         if expected[key] != actual[key]})


def test_lane_failure_alert_and_exception_observations():
    """The configured alert must emit, and exceptions retain their messages."""
    assert not observe_lane_failure_cell(allow_metered=True, lane_call_alerts=False)["alert"]
    assert observe_lane_failure_cell(allow_metered=True, lane_call_alerts=True)["alert"]
    auth_result = observe_lane_failure_cell(allow_metered=True, auth="no", lane_call_alerts=True)
    assert auth_result["alert"] and auth_result["rows"]["lane_health"] == 1
    failure_result = observe_lane_failure_cell(marked=True, pinned=True, refuse_billed=True, ledger_fails=True)
    assert failure_result["reason"] == "ledger fixture write failed"
    substitute_result = observe_lane_failure_cell(marked=True, choice="substitute_available",
                                                  substitute_failure=True, no_metered_fallback=True)
    assert substitute_result["type"] == "LaneUnavailableRefusal"


def test_lane_failure_warning_ledger_isolated_per_cell():
    """A cell cannot alter the process warning ledger used by later cells."""
    from spendguard.generate.execution import adapters

    with patch.object(adapters, "_MAXTOK_WARN_LEDGER", set()) as external_ledger:
        observe_lane_failure_cell(guarded_entry=True)
        assert not external_ledger, external_ledger
    with patch.object(adapters, "_lane_echoed", set()) as external_echoes:
        observe_lane_failure_cell(failure="success")
        assert not external_echoes, external_echoes
    with patch.object(adapters, "_SUBST_WARN_LEDGER", set()) as external_substitutions:
        observe_lane_failure_cell(guarded_entry=True, caller_intent=True, ready_alternate=True,
                                  no_metered_fallback=True)
        assert not external_substitutions, external_substitutions


def test_lane_failure_announcement_throttle_and_declared_tier():
    """Prior alerts suppress repeats, and the declared served tier picks the replacement."""
    assert observe_lane_failure_cell(allow_metered=True, lane_call_alerts=True)["alert"]
    assert not observe_lane_failure_cell(allow_metered=True, lane_call_alerts=True,
                                         prior_announcement=True)["alert"]
    inputs = {"marked": True, "choice": "substitute_available"}
    assert observe_lane_failure_cell(**inputs)["substitution"] == LANE_GRID_SUBSTITUTE
    assert observe_lane_failure_cell(**inputs, tier_declared=True)["substitution"] == LANE_GRID_TIER_SUBSTITUTE
    assert observe_lane_failure_cell(quota_evidence="over")["type"] == "PlanQuotaRefusal"
    assert observe_lane_failure_cell(quota_evidence="no_cap")["type"] == "LaneUnavailableRefusal"
    assert observe_lane_failure_cell(invalid_recovery=True)["type"] == "LaneRecoveryViolation"
    assert observe_lane_failure_cell(avoid_lane=True)["type"] == "PlanQuotaRefusal"
    assert observe_lane_failure_cell(avoid_lane=True, auth_over_quota=True)["type"] == "LaneUnavailableRefusal"


def test_lane_failure_transient_classification_observed():
    """Recovery records transient status and transport failures distinctly from ambiguity."""
    for failure in ("http_transient", "transient_error"):
        result = observe_lane_failure_cell(failure=failure)
        assert result["classifications"] and set(result["classifications"]) == {"transient"}, result
    assert set(observe_lane_failure_cell(failure="generic")["classifications"]) == {"ambiguous"}


def test_lane_failure_caller_intent_recovers_on_ready_alternate():
    """A public intent supplies the context used by recovery after a lane failure."""
    args = {"guarded_entry": True, "ready_alternate": True, "no_metered_fallback": True}
    unlabelled = observe_lane_failure_cell(**args)
    labelled = observe_lane_failure_cell(**args, caller_intent=True)
    assert unlabelled["type"] == "LaneUnavailableRefusal", unlabelled
    assert labelled["substitution"] == LANE_GRID_ALTERNATE, labelled


def test_lane_failure_guarded_and_proactive_recovery():
    """Exercise public admission and proactive substitute success and exhaustion."""
    success = observe_lane_failure_cell(guarded_entry=True, proactive_substitute=True)
    assert success["substitution"] == LANE_GRID_SUBSTITUTE, success
    failed = observe_lane_failure_cell(guarded_entry=True, proactive_substitute=True,
                                       substitute_failure=True, metered_failure=True,
                                       allow_metered_fallback=True)
    assert set(failed["models"]) == {LANE_GRID_MODEL.split(":", 1)[1], LANE_GRID_SUBSTITUTE}, failed
    args = {"caller_intent": True, "metered_failure": True, "allow_metered_fallback": True}
    assert observe_lane_failure_cell(**args)["type"] == "CallResult"
    guarded = observe_lane_failure_cell(**args, guarded_entry=True)
    assert guarded["type"] == "LaneUnavailableRefusal"
    assert guarded["reason"] == "miss:unknown"


def test_lane_failure_shared_cooldown_retries_configured_lane():
    """With admission fixed, shared cooldown alone does not suppress lane recovery."""
    inputs = {"choice": "substitute_unavailable", "no_metered_fallback": True}
    assert observe_lane_failure_cell(**inputs, lane_cooling=True) == observe_lane_failure_cell(**inputs)


def test_lane_failure_active_mark_precedes_success():
    """The review case has a live mark older than the ledger success."""
    import lane_failure_history_fixture as history_fixture
    from spendguard.analyze.measurement import lane_servability

    original_install = history_fixture.install_lane_failure_history
    captured = {}

    def capture_active_mark_history(**kwargs):
        captured.update(kwargs)
        return original_install(**kwargs)

    with patch.object(history_fixture, "install_lane_failure_history", capture_active_mark_history):
        observe_lane_failure_cell(evidence="active_mark_new_success", choice="pinned",
                                  no_metered_fallback=True, ledger_fails=True, guarded_entry=True)
    raw = LANE_GRID_MODEL.split(":", 1)[1]
    mark = datetime.fromisoformat(captured["mark_times"][raw])
    success = datetime.fromisoformat(captured["recent_outcomes"][raw]["last_ok"])
    ttl_hours = lane_servability._int_cfg(
        "mark_ttl_hours", lane_servability._LANE_MARK_TTL_HOURS_DEFAULT, "SPENDGUARD_LANE_MARK_TTL_HOURS")
    assert mark < success
    assert success - mark < timedelta(hours=ttl_hours)
    assert captured["write_error"] is not None


def test_lane_failure_suite_refresh_writes_scratch_reference():
    """The fixture refresh re-observes all selected cells outside the checkout."""
    from lane_failure_reference_text import LANE_REFERENCE_FILE, read_lane_failure_reference

    repository = Path(__file__).resolve().parents[1]
    source = repository / "tests" / "fixtures" / LANE_REFERENCE_FILE
    with tempfile.TemporaryDirectory() as temporary:
        output = Path(temporary) / LANE_REFERENCE_FILE
        result = subprocess.run(
            [sys.executable, str(repository / "scripts" / "probe" / "build_lane_failure_suite.py"),
             "--refresh", "--output", str(output)],
            cwd=repository, capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        refreshed = read_lane_failure_reference(output)
        recorded = read_lane_failure_reference(source)
        assert [row["cell"] for row in refreshed["rows"]] == [row["cell"] for row in recorded["rows"]]
        assert all("observed" in row and "branches" in row for row in refreshed["rows"])


if __name__ == "__main__":
    test_lane_failure_five_observed_cells()
    test_lane_failure_alert_and_exception_observations()
    test_lane_failure_warning_ledger_isolated_per_cell()
    test_lane_failure_announcement_throttle_and_declared_tier()
    test_lane_failure_transient_classification_observed()
    test_lane_failure_caller_intent_recovers_on_ready_alternate()
    test_lane_failure_guarded_and_proactive_recovery()
    test_lane_failure_shared_cooldown_retries_configured_lane()
    test_lane_failure_active_mark_precedes_success()
    test_lane_failure_suite_refresh_writes_scratch_reference()
    print("PASS: five observed lane-failure cells and alert, exception, substitute observations")
