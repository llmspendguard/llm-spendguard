"""Lane + metered reachability sweep — prove every subscription lane ($0) and every keyed metered provider can
actually SERVE a call, so the routing layer has a reliable, current picture of what is up.

$0 for the lanes (the existing print-mode probe). Metered: ONE tiny call per keyed provider, to a cheap chat
model. The target per provider is config reliability.probe_models[provider], else a named cheap-chat default,
else the cheapest LIVE model with OUTPUT pricing derived from the served catalog (embeddings/inputs-only priced
models fall out naturally). The default map is a config DEFAULT (overridable), and every target is checked against
the live catalog at dispatch, so a rotated id is caught, not sent blind.

ESTIMATE-FIRST (the spend protocol): sweep(run=False) returns the plan + a $ estimate and spends NOTHING;
sweep(run=True) executes and returns the reachability matrix — per resource {reachable, executor, cost, reason}.
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors

from ...capability_cli_parsing import registered_cli_option_token
import hashlib
import json
import logging
import traceback
import time
import threading
import os
import contextvars
from typing import TypedDict, NotRequired, Literal

from ... import config
from ...ledger_writer import (best_effort_ledger_function,
                            run_ledger_write, current_ledger_writer_connection)


_PROBE_IN, _PROBE_OUT = 12, 8          # a one-line probe prompt + a one-word reply
_HEALTH_NO_PROBE_TARGET = "no probe target"
_SWEEP_SETUP_REASON_SINK = contextvars.ContextVar("sweep_setup_reason_sink", default=None)
_REMEDIATION_REASON_SINK = contextvars.ContextVar("remediation_reason_sink", default=None)
_METERED_REASON_SINK = contextvars.ContextVar("metered_reason_sink", default=None)
_HEALTH_WRITE_REASON_SINK = contextvars.ContextVar("health_write_reason_sink", default=None)
_HEALTH_SWEEP_SETUP_STOP = threading.Event()   # cooperative release for an in-flight setup at interpreter exit
_health_sweep_setup_threads = []
_health_sweep_setup_lock = threading.Lock()


def _reset_health_sweep_setup_in_child():
    global _HEALTH_SWEEP_SETUP_STOP, _health_sweep_setup_threads, _health_sweep_setup_lock
    _HEALTH_SWEEP_SETUP_STOP = threading.Event()
    _health_sweep_setup_threads = []
    _health_sweep_setup_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_health_sweep_setup_in_child)


def stop_health_sweep_setup_worker(deadline=None):
    """Stop setup admission and bound joins on its real work."""
    with _health_sweep_setup_lock:
        _HEALTH_SWEEP_SETUP_STOP.set()
        workers = tuple(_health_sweep_setup_threads)
    from spendguard.store.configuration import join_package_exit_thread
    for worker in workers:
        join_package_exit_thread(worker, deadline)


class SweepReasonAccumulator:
    """Share first-observed failure reasons across deadline-bounded workers."""

    def __init__(self):
        self._lock = threading.Lock()
        self._reasons = []
        self._causes = []

    def __call__(self, reason):
        self.record_sweep_reason(reason)

    def record_sweep_reason(self, reason):
        if reason:
            with self._lock:
                if reason not in self._reasons:
                    self._reasons.append(reason)
                    self._causes.append({"kind": "warning", "source": "sweep", "reason": reason,
                                         "exception_type": None, "exception_message": None})

    def record_health_cause(self, kind, source, reason, exception=None):
        cause = {"kind": kind, "source": source, "reason": reason,
                 "exception_type": type(exception).__name__ if exception else None,
                 "exception_message": repr(exception) if exception else None}
        with self._lock:
            if cause not in self._causes:
                self._causes.append(cause)
            if kind != "ok" and reason and reason not in self._reasons:
                self._reasons.append(reason)
        if exception:
            message = str(exception)
            with self._lock:
                cause["exception_message"] = message

    def snapshot_health_causes(self):
        with self._lock:
            return list(self._causes)

    def snapshot_sweep_reasons(self):
        with self._lock:
            return list(self._reasons)

    def enrich_sweep_reason(self, initial, detailed):
        with self._lock:
            if initial in self._reasons:
                position = self._reasons.index(initial)
                if detailed in self._reasons:
                    duplicate = self._reasons.index(detailed)
                    if duplicate < position:
                        self._reasons.pop(position)
                        return
                    self._reasons.pop(duplicate)
                self._reasons[position] = detailed
                for cause in self._causes:
                    if cause["reason"] == initial:
                        cause["reason"] = detailed


def _record_sweep_setup_exception(stage, exception):
    collector = _SWEEP_SETUP_REASON_SINK.get()
    if collector is not None:
        collector.record_health_cause("unreviewed", stage, f"{stage}: {type(exception).__name__}: {exception}", exception)
LANE_HEALTH_FRESHNESS_HOURS = 48


def _probe_default(provider):
    """A cheap CHAT model to probe `provider`, DERIVED from the model catalog (the SSOT — concern 'model_catalog'):
    the provider's lowest OUTPUT-priced catalog entry. No hardcoded per-provider literal (those drift — the catalog
    once named a stale 'gemini-flash-latest' here). None when the catalog has no priced model for the provider; the
    caller then falls back to the cheapest LIVE-served model. reliability.probe_models config still overrides."""
    from ... import model_catalog
    best = None
    for rid, rec in model_catalog.all_records().items():
        if rec.get("provider") != provider:
            continue
        if rec.get("successor") or rec.get("retired_alias_of"):
            continue
        caps = rec.get("capabilities")
        if not isinstance(caps, dict) or caps.get("mode") != "chat":
            continue          # Reachability uses the declared chat class; specialized endpoints are not chat targets.
        out = (rec.get("price") or {}).get("out")
        if out is not None and (best is None or out < best[0]):
            best = (out, rec.get("metered_id") or rid)
    return best[1] if best else None


def _metered_target(provider):
    """The model to probe a provider's metered API: config override → a model THIS install actually depends on for
    this provider → named cheap-chat default (if the live catalog serves it) → the cheapest LIVE model with OUTPUT
    pricing. None when the provider has no usable target. Derived, never a blind hardcode."""
    ov = config._cfg_get("reliability", "probe_models", None)
    if isinstance(ov, dict) and ov.get(provider):
        return ov[provider]
    # PREFER a model the user's config actually calls for this provider (advisor.model/judge/tiers/lane_models), so
    # the check verifies the ids you DEPEND on (e.g. kimi-k3) rather than merely the cheapest one served. Explicit
    # `reliability.probe_models` still wins above.
    try:
        import spendguard.manage.admission.admission_accessors as model_preflight
        import spendguard.manage.admission.admission_accessors as _g
        for spec in model_preflight.resolve_configured_specs():
            if _g.resolve__provider_of(spec) == provider:
                return spec.split(":", 1)[-1]
    except Exception as exc:
        _record_sweep_setup_exception("probe target configuration failed", exc)
    from ... import pricing
    from ...store.reference_data import reference_data_accessors
    live = set(reference_data_accessors.resolve_live_model_ids(provider) or [])
    default = _probe_default(provider)                    # catalog-derived cheapest (SSOT), not a hardcoded literal
    if default and (not live or default in live):        # trust the default unless the catalog positively lacks it
        return default
    best = None
    for mid in sorted(live):
        try:
            out = pricing.price(f"{provider}:{mid}").get("out")
        except Exception as exc:
            _record_sweep_setup_exception("probe target pricing failed", exc)
            out = None
        if out and (best is None or out < best[0]):
            best = (out, mid)
    return best[1] if best else default


def plan():
    """{lanes: [(lane, model)], metered: [(provider, model)]} — every configured lane + every keyed metered
    provider, including those without a derivable probe target."""
    lane_models = config._cfg_get("advisor", "lane_models", {}) or {}
    lanes = [(lane, lane_models.get(lane)) for _p, (lane, _m) in sorted(_execution_accessors.resolve__LANES().items())]
    metered = []
    for prov in sorted(_execution_accessors.PROVIDERS):
        try:
            if not config.api_key((_execution_accessors.PROVIDERS[prov].get("key_env") or "")):
                continue
            t = _metered_target(prov)
        except Exception as exc:
            _record_sweep_setup_exception(f"probe target planning failed for {prov}", exc)
            t = None
        metered.append((prov, t))
    return {"lanes": lanes, "metered": metered}


def sweep_estimate(pl=None):
    """Zero-spend $ estimate of the metered half (the lanes are $0). Tiny prompt + reply per provider."""
    from ... import pricing
    pl = pl or plan()
    rows, total = [], 0.0
    for prov, mid in pl["metered"]:
        try:
            c = pricing.realtime_cost(f"{prov}:{mid}", _PROBE_IN, _PROBE_OUT) if mid else None
        except Exception as exc:
            _record_sweep_setup_exception("probe estimate failed", exc)
            c = None
        rows.append((prov, mid, c))
        total += (c or 0.0)
    return {"metered_cost": total, "rows": rows, "n_lanes": len(pl["lanes"]), "n_metered": len(pl["metered"])}


# Leaves a margin for serialization and transport within a typical 60-second MCP client window.
HEALTH_OVERALL_DEADLINE_S = 45.0
HEALTH_PROBE_WORKERS = 8
HEALTH_WARMUP_DEADLINE_S = 20.0
HEALTH_STALE_DEFAULT_HOURS = 48
_PROBE_OUT_TOKENS = 64          # a reachability ping only needs room for "ok" — deliberately tiny so a reasoning model's probe stays fast

_FAILURE_KIND_LABELS = {
    "client_bug": "adapter/client bug",
    "indeterminate": "indeterminate failure (cannot attribute to provider vs client)",
}


def _probe_metered_one(prov, mid, timeout_s):
    """One raw-metered-key liveness probe (metered_only) → (prov, {model, reachable, cost, executor, latency,
    reason}). `reachable` is the RAW KEY authenticated — reached AND served_by_metered_api, never a lane route
    (see sweep's docstring). Isolated from the loop so the metered sweep runs all providers CONCURRENTLY: the
    serial version took up to len(metered)*timeout_s and overran the spendguard_health(run=true) MCP call window,
    while one hung provider is already bounded to timeout_s. Never raises — a probe error is recorded as down."""
    import time as _t
    t0 = _t.monotonic()
    try:
        r = _execution_accessors.resolve_call(f"{prov}:{mid}", "Reply with one word: ok.", sig="spendguard:reliability-sweep",
                          max_tokens=_PROBE_OUT_TOKENS, timeout_s=timeout_s, _probe=True, metered_only=True)
    except Exception as e:                               # a probe must never break the sweep — record it as down
        collector = _METERED_REASON_SINK.get()
        initial_reason = repr(e)
        if collector is not None:
            collector.record_sweep_reason(initial_reason)
        import traceback
        request_shape = {"model": f"{prov}:{mid}", "prompt_type": "str", "sig": "spendguard:reliability-sweep",
                         "max_tokens": _PROBE_OUT_TOKENS, "timeout_s": timeout_s,
                         "_probe": True, "metered_only": True}
        detailed_reason = f"{initial_reason}\nrequest_shape={request_shape!r}\n{traceback.format_exc()}"
        if collector is not None:
            collector.enrich_sweep_reason(initial_reason, detailed_reason)
        return prov, {"model": mid, "reachable": False, "cost": None, "executor": None,
                      "latency": round(_t.monotonic() - t0, 2), "latency_s": _t.monotonic() - t0,
                      "timed_out": isinstance(e, TimeoutError), "reason": detailed_reason,
                      "causes": [{"kind": "unreviewed", "source": f"metered:{prov}", "reason": detailed_reason,
                                  "exception_type": type(e).__name__, "exception_message": str(e)}]}
    # adapters' TYPED `truncated` flag means the model produced MORE than the tiny probe cap — it ANSWERED (a
    # verbose model overruns "ok") — so the endpoint is REACHABLE. Reading that structured boolean is parsing a
    # known field, not judging the reply. The RAW KEY is VERIFIED only if the metered API actually served it —
    # never a lane. metered_only=True should guarantee that (served_by_metered_api); the AND is the belt: a probe
    # that somehow rode a lane does NOT verify the key (the exact bug this guards — a lane-routed success marking a
    # stale key green).
    _err = r.get("error")
    _truncated = r.get("truncated") is True
    _executor = r.get("executor")
    _reached = (not _err) or _truncated
    _key_ok = _reached and bool(r.get("served_by_metered_api"))
    _reason = None
    _failure_kind = None
    if not _key_ok:
        collector = _METERED_REASON_SINK.get()
        initial_reason = str(_err) if _err else None
        if collector is not None and initial_reason:
            collector.record_sweep_reason(initial_reason)
        if _reached and not r.get("served_by_metered_api"):
            _failure_kind = "routing_bug"
            _reason = "probe routed via lane %r — raw metered key NOT verified" % _executor
        else:
            _failure_kind = r.get("failure_kind")
            if _failure_kind is None:
                _failure_kind = _execution_accessors.resolve__exception_failure_kind(None, r.get("status_code"))
            label = _FAILURE_KIND_LABELS.get(_failure_kind, _failure_kind.replace("_", " "))
            origin = " at %s" % r["error_origin"] if r.get("error_origin") else ""
            detail = "%s: %s" % (r.get("error_type"), _err) if r.get("error_type") else str(_err)
            _reason = f"{label}: {detail}{origin}"
        if collector is not None and initial_reason:
            collector.enrich_sweep_reason(initial_reason, _reason)
    kind = "unreviewed" if r.get("timed_out") else "ok" if _key_ok else "failure"
    cause = {"kind": kind, "source": f"metered:{prov}",
             "reason": _reason or ("probe succeeded" if _key_ok else "probe timed out"),
             "exception_type": r.get("error_type"), "exception_message": str(_err) if _err else None}
    return prov, {"model": mid, "reachable": _key_ok, "cost": r.get("cost"),
                  "executor": _executor, "latency": r.get("latency"), "latency_s": r.get("latency"),
                  "cold_start_s": r.get("cold_start_s"),
                  "timed_out": bool(r.get("timed_out")), "status_code": r.get("status_code"),
                  "exit_status": r.get("exit_status"), "reason": _reason,
                  "failure_kind": _failure_kind, "causes": [cause]}


class HealthCause(TypedDict):
    """An observation contributing to a health outcome."""
    kind: Literal["ok", "warning", "failure", "unreviewed"]
    source: str
    reason: str
    exception_type: NotRequired[str | None]
    exception_message: NotRequired[str | None]


def derive_health_outcome(causes):
    """Derive every public outcome field from the same ordered observations."""
    kinds = {cause["kind"] for cause in causes}
    if "failure" in kinds:
        outcome, partial, exit_code, label = "failed", "unreviewed" in kinds, 2, "FAILED"
    elif "unreviewed" in kinds or not kinds:
        outcome, partial, exit_code, label = "UNREVIEWED", True, 1, "UNREVIEWED"
    elif "warning" in kinds:
        outcome, partial, exit_code, label = "warn", False, 0, "WARN"
    else:
        outcome, partial, exit_code, label = "ok", False, 0, "OK"
    return {"outcome": outcome, "status": outcome, "partial": partial,
            "exit_code": exit_code, "label": label}


def _health_probe_cause(group, resource, row):
    return {"kind": "unreviewed", "source": f"{group}:{resource}",
            "reason": str(row.get("reason") or "legacy probe record carries no causes"),
            "exception_type": row.get("exception_type"), "exception_message": row.get("exception_message")}



def sweep_outcome(result, *, read_error=None, write_failed=False, reasons=None):
    """Attach observations and derive all outcome fields for reporting surfaces."""
    has_explicit_causes = "causes" in result
    causes = list(result.get("causes") or [])
    if reasons is not None:
        for cause in reasons.snapshot_health_causes():
            if cause not in causes:
                causes.append(cause)
    if not has_explicit_causes:
        for group in ("metered", "lanes"):
            for resource, row in (result.get(group) or {}).items():
                observations = row.get("causes")
                if not observations:
                    observations = [_health_probe_cause(group, resource, row)]
                for observation in observations:
                    if observation not in causes:
                        causes.append(observation)
    if not has_explicit_causes and not causes:
        causes.append({"kind": "unreviewed", "source": "sweep", "reason": "legacy record carries no causes"})
    elif not has_explicit_causes and not result.get("lanes") and not any(c["kind"] == "unreviewed" for c in causes):
        causes.append({"kind": "unreviewed", "source": "sweep", "reason": "no lane probe completed"})
    if read_error:
        causes.append({"kind": "unreviewed", "source": "health read", "reason": f"health read failed: {read_error}"})
    if write_failed:
        detail = write_failed if isinstance(write_failed, str) else "health write failed; results were not persisted"
        causes.append({"kind": "unreviewed", "source": "health write", "reason": detail})
    result["causes"] = causes
    result.update(derive_health_outcome(causes))
    result["outcome_reasons"] = list(dict.fromkeys(c["reason"] for c in causes if c["kind"] != "ok" and c["reason"]))
    if reasons is not None:
        for reason in result["outcome_reasons"]:
            reasons.record_sweep_reason(reason)
    return result["outcome"]


def sweep(run=False, timeout_s=20, deadline=None, reasons=None):
    """Estimate or concurrently probe lanes and metered providers within one monotonic deadline."""
    from concurrent.futures import wait
    from spendguard.store.configuration import new_package_exit_bounded_executor
    shared_reasons = reasons if reasons is not None else SweepReasonAccumulator()
    if deadline is None:
        deadline = time.monotonic() + HEALTH_OVERALL_DEADLINE_S
    if not run:
        token = _SWEEP_SETUP_REASON_SINK.set(shared_reasons)
        try:
            pl = plan()
            estimate = sweep_estimate(pl)
        except Exception as exc:
            shared_reasons.record_health_cause("unreviewed", "setup", f"setup failed: {type(exc).__name__}: {exc}", exc)
            result = {"estimate": None, "lanes": {}, "metered": {},
                      "setup_error": f"{type(exc).__name__}: {exc}"}
            sweep_outcome(result, reasons=shared_reasons)
            return result
        finally:
            _SWEEP_SETUP_REASON_SINK.reset(token)
        result = {"estimate": estimate, "lanes": {}, "metered": {}, "causes": [],
                  "warmup_s": 0.0, "lane_scheduling": {}}
        sweep_outcome(result, reasons=shared_reasons)
        return result
    from spendguard.platform import platform_accessors as _platform_accessors
    import queue
    warmup_started = time.monotonic()
    setup_result = queue.Queue(maxsize=1)
    sdk_errors = {}

    def _health_sweep_setup():
        token = _SWEEP_SETUP_REASON_SINK.set(shared_reasons)
        try:
            pl = plan()
            estimate = sweep_estimate(pl)
            if any(mid for _, mid in pl["metered"]):
                if _HEALTH_SWEEP_SETUP_STOP.is_set():
                    # Interpreter exit stopped the sweep; nobody consumes the result.
                    return
                import importlib
                for sdk in ("anthropic", "openai"):
                    try:
                        importlib.import_module(sdk)
                    except ImportError:
                        pass  # The adapter reports a missing optional SDK.
                    except Exception as error:
                        sdk_errors[sdk] = error
                _platform_accessors.resolve_register_consumer()
            setup_result.put((pl, estimate, None))
        except Exception as exc:
            shared_reasons.record_health_cause("unreviewed", "setup", f"setup failed: {type(exc).__name__}: {exc}", exc)
            setup_result.put((None, None, exc))
        finally:
            _SWEEP_SETUP_REASON_SINK.reset(token)

    global _health_sweep_setup_thread
    if _HEALTH_SWEEP_SETUP_STOP.is_set():
        # After the interpreter-exit stop, no setup thread restarts: answer with the
        # stopped partial shape instead of starting a worker nobody will stop.
        shared_reasons.record_health_cause("unreviewed", "warmup", "interpreter exit stopped the sweep")
        result = {"estimate": None, "lanes": {}, "metered": {},
                  "partial_reason": "interpreter exit stopped the sweep",
                  "warmup_s": time.monotonic() - warmup_started, "lane_scheduling": {}}
        sweep_outcome(result, reasons=shared_reasons)
        return result
    _health_sweep_setup_thread = threading.Thread(target=_health_sweep_setup,
                                                  name="spendguard-health-sweep-setup", daemon=True)
    from spendguard.store.configuration import (
        EXIT_PHASE_LEDGER_WORKERS, register_configured_package_exit_stop,
    )
    with _health_sweep_setup_lock:
        if not _HEALTH_SWEEP_SETUP_STOP.is_set() and register_configured_package_exit_stop(
                "health_sweep_setup", EXIT_PHASE_LEDGER_WORKERS, stop_health_sweep_setup_worker):
            _health_sweep_setup_threads.append(_health_sweep_setup_thread)
            _health_sweep_setup_thread.start()
    try:
        pl, estimate, setup_error = setup_result.get(timeout=min(HEALTH_WARMUP_DEADLINE_S, max(0.0, deadline - time.monotonic())))
    except queue.Empty:
        shared_reasons.record_health_cause("unreviewed", "warmup", "warm-up deadline exceeded")
        result = {"estimate": None, "lanes": {}, "metered": {},
                  "partial_reason": "warm-up deadline exceeded", "warmup_s": time.monotonic() - warmup_started,
                  "lane_scheduling": {}}
        sweep_outcome(result, reasons=shared_reasons)
        return result
    if setup_error is not None:
        result = {"estimate": None, "lanes": {}, "metered": {},
                  "partial_reason": f"setup failed: {type(setup_error).__name__}: {setup_error}",
                  "setup_error": f"{type(setup_error).__name__}: {setup_error}",
                  "warmup_s": time.monotonic() - warmup_started, "lane_scheduling": {}}
        sweep_outcome(result, reasons=shared_reasons)
        return result
    out = {"estimate": estimate, "lanes": {}, "metered": {},
           "warmup_s": time.monotonic() - warmup_started, "lane_scheduling": {}}
    pool = new_package_exit_bounded_executor(max_workers=HEALTH_PROBE_WORKERS)
    futures = {}

    def _timed_health_metered_probe(prov, mid, budget):
        token = _METERED_REASON_SINK.set(shared_reasons)
        try:
            if prov in sdk_errors:
                raise sdk_errors[prov]
            result = _probe_metered_one(prov, mid, budget)
            if not result[1].get("reachable"):
                shared_reasons.record_sweep_reason(result[1].get("reason"))
            return result, time.monotonic()
        finally:
            _METERED_REASON_SINK.reset(token)

    def _capture_health_probe(probe, label, *args, **kwargs):
        try:
            return probe(*args, **kwargs), None
        except Exception as error:
            reason = f"{label} probe failed: {type(error).__name__}: {error}"
            shared_reasons.record_health_cause("unreviewed", label, reason, error)
            return None, reason

    for prov, mid in pl["metered"]:
        if not mid:
            missing_target = {"kind": "unreviewed", "source": f"metered:{prov}",
                              "reason": _HEALTH_NO_PROBE_TARGET}
            out["metered"][prov] = {"model": None, "reachable": False, "cost": None,
                                    "executor": None, "reason": _HEALTH_NO_PROBE_TARGET,
                                    "causes": [missing_target]}
            continue
        began = time.monotonic()
        budget = min(timeout_s, max(0.0, deadline - began))
        futures[pool.submit(contextvars.copy_context().run, _capture_health_probe,
                            _timed_health_metered_probe, "metered", prov, mid, budget)] = ("metered", (prov, mid, budget < timeout_s), began)
    try:
        done, unfinished = wait(futures, timeout=max(0.0, deadline - time.monotonic()))
        # Do not start CPU-heavy CLIs while metered requests are in flight.
        if pl["lanes"] and not unfinished and time.monotonic() < deadline:
            started = time.monotonic()
            lane_future = pool.submit(contextvars.copy_context().run, _capture_health_probe,
                                      _platform_accessors.resolve_probe, "lane", timeout_s=timeout_s, deadline=deadline,
                                      scheduling=out["lane_scheduling"], include_disabled=True, record_reason=shared_reasons)
            futures[lane_future] = ("lanes", None, started)
            lane_done, lane_unfinished = wait([lane_future], timeout=max(0.0, deadline - time.monotonic()))
            done |= lane_done
            unfinished |= lane_unfinished
        else:
            if pl["lanes"]:
                shared_reasons.record_sweep_reason("overall deadline exceeded")
            for lane, _ in pl["lanes"]:
                out["lanes"][lane] = {"reachable": False, "cost": 0.0, "reason": "overall deadline exceeded",
                    "latency": 0.0, "latency_s": 0.0, "timed_out": True, "timeout_clipped": True,
                    "causes": [{"kind": "unreviewed", "source": f"lanes:{lane}", "reason": "overall deadline exceeded"}]}
        for future in done:
            kind, target, _ = futures[future]
            probe_result, reason = future.result()
            if reason is not None:
                if kind == "lanes":
                    out["partial_reason"] = reason
                else:
                    prov, mid, _ = target
                    out["metered"][prov] = {"model": mid, "reachable": False, "cost": None,
                                            "executor": None, "reason": reason, "causes": shared_reasons.snapshot_health_causes()}
                continue
            if kind == "lanes":
                lane_rows = probe_result
                for row in lane_rows:
                    if not row.get("skipped"):
                        if not row.get("ok"):
                            shared_reasons.record_sweep_reason(row.get("error"))
                        out["lanes"][row["lane"]] = {"reachable": bool(row.get("ok")), "cost": 0.0,
                            "reason": row.get("error"), "latency": row.get("latency_s"),
                            "latency_s": row.get("latency_s"), "timed_out": row.get("timed_out", False),
                            "status_code": row.get("status_code"), "exit_status": row.get("exit_status"),
                            "timeout_clipped": row.get("timeout_clipped", False), "causes": row.get("causes", [])}
            else:
                (prov, result), completed = probe_result
                if result.get("timed_out") and futures[future][1][2] and completed >= deadline:
                    shared_reasons.record_sweep_reason("overall deadline exceeded")
                    deadline_cause = {"kind": "unreviewed", "source": f"metered:{prov}", "reason": "overall deadline exceeded"}
                    result = {**result, "reason": "overall deadline exceeded", "timeout_clipped": True,
                              "causes": [*result.get("causes", []), deadline_cause]}
                out["metered"][prov] = result
        for future in unfinished:
            shared_reasons.record_sweep_reason("overall deadline exceeded")
            kind, target, began = futures[future]
            elapsed = time.monotonic() - began
            if kind == "metered":
                prov, mid, _ = target
                out["metered"][prov] = {"model": mid, "reachable": False, "cost": None,
                    "executor": None, "reason": "overall deadline exceeded", "latency": elapsed,
                    "latency_s": elapsed, "timed_out": True,
                    "causes": [{"kind": "unreviewed", "source": f"metered:{prov}", "reason": "overall deadline exceeded"}]}
            else:
                for lane, _ in pl["lanes"]:
                    out["lanes"][lane] = {"reachable": False, "cost": 0.0,
                        "reason": "overall deadline exceeded", "latency": elapsed,
                        "latency_s": elapsed, "timed_out": True,
                        "causes": [{"kind": "unreviewed", "source": f"lanes:{lane}", "reason": "overall deadline exceeded"}]}
            future.cancel()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    sweep_outcome(out, reasons=shared_reasons)
    return out


_REMEDIATION_CACHE_VERSION = "v2"
_REMEDIATION_CACHE_TTL_S = 24 * 60 * 60
_REMEDIATION_WORKERS = 8
_AUTH_HTTP_STATUSES = frozenset((401, 403))
_QUOTA_HTTP_STATUSES = frozenset((402, 429))

_REMEDIATE_SYS = (
    "The structured failure class is authoritative: timeout means the probe exceeded its deadline, "
    "not that authentication failed. Never recommend login solely for a timeout. For a timeout, "
    "check lane reachability, latency, capacity and its configured deadline; codex uses a cold probe, "
    "claude-code checks its CLI, gemini/agy checks its CLI, and zai checks its CLI. "
    "You diagnose why a spendguard LLM LANE (a subscription CLI: codex/claude-code/gemini/zai) or a metered "
    "PROVIDER is unreachable, and tell the USER the exact fix. Given the resource and its error string, return: "
    "issue (one line — what is actually wrong), fix (one line — what the user must do), command (the exact shell "
    "command or console action, or '' if none). Known patterns: OAuth/session expired or 'could not be refreshed' "
    "or not logged in → re-login (claude-code: `claude auth login` then verify `claude auth status` shows "
    "loggedIn:true — NOT setup-token, which does not persist for the headless lane; codex: `codex login`; "
    "gemini/agy: re-auth the agy CLI); "
    "credits/prepayment depleted or a billing 402/429-credit → top up that provider's billing console; an API "
    "'not enabled'/'has not been used in project' → enable it (e.g. `gcloud services enable aiplatform.googleapis"
    ".com --project=<id>`); a plain rate limit (429 no-credit) → transient, it retries with backoff, no user "
    "action; an 'invalid/unknown model' → the configured model name is STALE, fix advisor.lane_models to a real "
    "id. Be specific to THIS error; do not invent a project id or account you were not given.")

_REMEDIATE_SCHEMA = {"type": "object", "properties": {
    "issue": {"type": "string"}, "fix": {"type": "string"}, "command": {"type": "string"}},
    "required": ["issue", "fix"]}


def _remediation_db():
    import spendguard.manage.admission.admission_accessors as budget
    if current_ledger_writer_connection() is None:
        run_ledger_write(_remediation_db)
        return budget.resolve__ledger_db()
    db = budget.resolve__ledger_db()
    with budget.resolve__lock():
        db.execute("CREATE TABLE IF NOT EXISTS lane_remediation "
                   "(signature TEXT PRIMARY KEY, kind TEXT, resource TEXT, issue TEXT, fix TEXT, command TEXT, ts TEXT)")
        db.commit()
    return db


def _remediation_failure_class(fields):
    """Classify only explicit transport facts; interpreting the error remains the model's job."""
    if fields.get("timed_out") is True:
        return "timeout"
    status = fields.get("status_code", fields.get("http_status"))
    if status in _AUTH_HTTP_STATUSES:
        return "auth"
    if status in _QUOTA_HTTP_STATUSES:
        return "quota"
    if fields.get("exit_status") not in (None, 0) or fields.get("exit_code") not in (None, 0):
        return "unreachable"
    return "other"


def _remediation_signature(kind, resource, reason, failure_class="other"):
    """Versioned identity includes the complete error and structured failure class."""
    value = json.dumps([_REMEDIATION_CACHE_VERSION, kind, resource, failure_class, reason], ensure_ascii=False)
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:24]


def _classify_remediation(kind, resource, reason, model=None, fields=None, deadline=None):
    """The fix for ONE unreachable resource — CACHED by signature (no re-pay for a known failure class), decided
    AGENTICALLY (what an error means + how to fix it is a judgement). The WHOLE error is sent (never truncated).
    Fail-open: on any non-deliberate failure, a generic remediation (never breaks the health check); a DELIBERATE
    stop propagates."""
    from ... import config
    import spendguard.manage.admission.admission_accessors as budget
    import spendguard.manage.admission.admission_accessors as gate
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    import datetime
    failure_class = _remediation_failure_class(fields or {})
    sig = _remediation_signature(kind, resource, reason, failure_class)
    cutoff = (datetime.datetime.now(datetime.timezone.utc) -
              datetime.timedelta(seconds=_REMEDIATION_CACHE_TTL_S)).isoformat(timespec="seconds")
    _remediation_db()
    with config.ledger_op(budget.BUDGET_AUXILIARY_POOL_KEY,
                          budget.resolve__ensure_budget_auxiliary_read_schema) as db, budget.resolve__lock():
        row = db.execute("SELECT issue,fix,command FROM lane_remediation WHERE signature=? AND ts>=?", (sig, cutoff)).fetchone()
    if row:
        return {"issue": row[0], "fix": row[1], "command": row[2] or "", "cached": True}
    model = model or config.advisor_model()
    prompt = f"resource: {kind} {resource}\nfailure class: {failure_class}\nerror: {reason}\n\nGive the user the fix."   # WHOLE error, never cut
    try:
        import time
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return {"issue": "Remediation deadline expired", "fix": "Run remediation again",
                    "command": "", "cached": False, "timed_out": True}
        timeout_options = {} if remaining is None else {"timeout_s": remaining}
        with _call_corpus_accessors.resolve_calls_context(intent="spendguard:lane-remediation"):
            # No max_tokens literal — the sig sizes the OUTPUT budget from this call-class's MEASURED p99 (the small
            # issue/fix/command JSON sits well under the floor), so there is no hand-picked cap to justify.
            r = _execution_accessors.resolve_call(model, prompt, system=_REMEDIATE_SYS,
                              schema=_REMEDIATE_SCHEMA, sig="spendguard:lane-remediation", **timeout_options)
    except Exception as e:
        if gate.resolve_is_deliberate_stop(e):
            raise
        collector = _REMEDIATION_REASON_SINK.get()
        initial_reason = f"remediation failed: {e!r}"
        if collector is not None:
            collector.record_sweep_reason(initial_reason)
        diagnostic = {"exception": repr(e), "traceback": traceback.format_exc()}
        if collector is not None:
            collector.enrich_sweep_reason(initial_reason, f"{initial_reason}\n{diagnostic['traceback']}")
        logging.getLogger(__name__).exception("Resource remediation failed")
        return {"issue": str(reason), "fix": "inspect the lane's auth/quota/model config", "command": "", "cached": False,
                "diagnostic": diagnostic, **({"timed_out": True} if isinstance(e, TimeoutError) else {})}
    j = _execution_accessors.resolve_structured_reply(r)
    if not isinstance(j, dict) or not j.get("issue"):
        return {"issue": str(reason), "fix": "inspect the lane's auth/quota/model config", "command": "", "cached": False}
    out = {"issue": str(j.get("issue"))[:200], "fix": str(j.get("fix"))[:200], "command": str(j.get("command") or "")[:200]}
    _persist_lane_remediation_verdict(sig, kind, resource, out)
    return {**out, "cached": False}


@best_effort_ledger_function
def _persist_lane_remediation_verdict(sig, kind, resource, out):
    import datetime
    import spendguard.manage.admission.admission_accessors as budget
    db = _remediation_db()
    with budget.resolve__lock():                                    # cache a REAL verdict so the next routine check is $0 for it
        db.execute("INSERT OR REPLACE INTO lane_remediation VALUES (?,?,?,?,?,?,?)",
                   (sig, kind, resource, out["issue"], out["fix"], out["command"],
                    datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")))
        db.commit()


def remediate(sweep_result, model=None, deadline=None, reasons=None):
    """Classify failed resources concurrently, returning pending actions at the monotonic deadline."""
    import time
    import contextvars
    from concurrent.futures import wait
    import spendguard.manage.admission.admission_accessors as gate
    from spendguard.store.configuration import new_package_exit_bounded_executor

    def _recorded_remediation(kind, name, fields):
        token = _REMEDIATION_REASON_SINK.set(reasons)
        try:
            result = _classify_remediation(kind, name, fields.get("reason"), model, fields, deadline)
        except Exception as error:
            if gate.resolve_is_deliberate_stop(error):
                raise
            detail = f"remediation failed: {type(error).__name__}: {error}"
            if reasons is not None:
                reasons.record_sweep_reason(detail)
            return {"issue": detail, "fix": "Run remediation again", "command": "", "cached": False,
                    **({"timed_out": True} if isinstance(error, TimeoutError) else {})}
        finally:
            _REMEDIATION_REASON_SINK.reset(token)
        if reasons is not None:
            diagnostic = result.get("diagnostic") or {}
            if diagnostic.get("exception"):
                reasons.record_sweep_reason(f"remediation failed: {diagnostic['exception']}\n{diagnostic.get('traceback', '')}")
            if result.get("timed_out"):
                reasons.record_sweep_reason("Remediation deadline expired")
        return result

    down = [(kind, name, fields) for kind, group in (("lane", "lanes"), ("metered", "metered"))
            for name, fields in (sweep_result.get(group) or {}).items()
            if not fields.get("reachable") and fields.get("reason") not in ("overall deadline exceeded", _HEALTH_NO_PROBE_TARGET)]
    if not down:
        return []
    pool = new_package_exit_bounded_executor(max_workers=min(len(down), _REMEDIATION_WORKERS))
    pending = {pool.submit(contextvars.copy_context().run, _recorded_remediation, kind, name, fields):
               (kind, name, fields) for kind, name, fields in down}
    timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
    try:
        done, unfinished = wait(pending, timeout=timeout)
        actions = []
        for future in done:
            kind, name, fields = pending[future]
            actions.append({"kind": kind, "resource": name, "reason": fields.get("reason"), **future.result()})
        for future in unfinished:
            if reasons is not None:
                reasons.record_sweep_reason("Remediation did not finish before the health deadline")
            kind, name, fields = pending[future]
            future.cancel()
            actions.append({"kind": kind, "resource": name, "reason": fields.get("reason"),
                            "issue": "Remediation did not finish before the health deadline",
                            "fix": "Run remediation again", "command": "", "cached": False, "timed_out": True})
        return actions
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def lane_login_hint(lane):
    """The exact re-login / activation step for a lane, authored ONCE in lane_registry (a LOOKUP of authored data,
    not a judgement about an error). '' if unknown. Used to surface the fix inline when a lane could not serve — the
    full auth-vs-other diagnosis remains the AGENTIC _classify_remediation on the health path."""
    try:
        from ... import lane_registry
        spec = lane_registry.lane_spec(lane)
        login = spec.get("login") if spec else None
        if isinstance(login, (tuple, list)):
            login = " ".join(str(x) for x in login)
        return str(login or "")
    except Exception:
        return ""


def lane_fallback_spend(since=None):
    """The metered $ this install spent FALLING OVER from each $0 lane — the "$0 savings lost while a lane was down"
    view, read straight from the durable calls ledger (the `fell_from` column adapters stamps at the failover site).
    Mechanical aggregation only — `SUM(cost) GROUP BY fell_from`, most-costly lane first — no judgement: WHY the lane
    was down lives in each row's outcome/provider_error and in lane_health; this answers only "how much did it cost."
    `since` is an inclusive ISO-timestamp lower bound on ts (e.g. the week's start). Returns
    [{lane, n_calls, metered_usd}]; [] on any error or a ledger not yet carrying the column. $0, read-only."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_lane_fallback_costs as read_lane_fallback_costs
    try:
        rows = read_lane_fallback_costs(since)
        return [{"lane": r[0], "n_calls": int(r[1]), "metered_usd": round(float(r[2] or 0.0), 4)} for r in rows]
    except Exception:
        return []






@best_effort_ledger_function
def note_lane_down(lane, reason):
    """EVENT-driven health: a lane's call AND its metered-API fallback both missed ONE call ('down'). A LONE down is a
    SUSPECTED blip — under load a lane misses a call, COOLS, is SKIPPED for its cooldown, and recovers on the next
    retry — so alarming on it is a false toast (the flapping seen under heavy fans). We RECORD it (the receipt
    surfaces it), but ALARM only on a SUSTAINED down: a 'down' while the lane is ALREADY an UNRESOLVED event-down
    (reachable=0, source 'event'), i.e. it failed AGAIN before ever serving successfully. Resolution is a real SUCCESS
    (note_lane_ok, called from adapters on a served call) or an authoritative sweep — never a clock, so no time
    threshold decides 'sustained'; the state lives in the SHARED lane_health row, so it is correct ACROSS processes.
    Throttled. $0, no LLM. NEVER raises — on the call path."""
    import datetime
    import spendguard.manage.admission.admission_accessors as budget
    now = datetime.datetime.now(datetime.timezone.utc)
    db = _health_db()
    with budget.resolve__lock():
        prev = _health_current_event_row(db, "lane", lane)
    if prev and prev[0] == 0 and (prev[1] or "") == "event-auth":
        return                                        # a CONFIRMED logout (note_lane_auth_down) outranks a generic
        #                                               'down' guess — keep it; note_lane_ok clears it on recovery
    # SUSTAINED = the row is ALREADY an unresolved event-down (a real success or a sweep would have cleared it) →
    # the lane failed again without recovering. A pure STATE read of the shared row, not a magnitude/time cutoff.
    sustained = bool(prev and prev[0] == 0 and (prev[1] or "").startswith("event"))
    fix, cmd = (prev[3], prev[4]) if prev else (None, None)
    try:                                             # refresh a cached remediation for THIS exact failure ($0); never
        with budget.resolve__lock():                           # clobber a known fix/command with an empty lookup — preserve it
            rr = db.execute("SELECT fix,command FROM lane_remediation WHERE signature=? AND ts>=?",
                            (_remediation_signature("lane", lane, reason),
                             (now - datetime.timedelta(seconds=_REMEDIATION_CACHE_TTL_S)).isoformat(timespec="seconds"))).fetchone()
        if rr and rr[0] is not None:
            fix, cmd = rr[0], rr[1]
    except Exception:
        pass
    with budget.resolve__lock():                               # record the down: the receipt surfaces it; note_lane_ok/sweep clears it
        table = "lane_health_v2" if _health_legacy_schema(db) else "lane_health"
        db.execute(f"INSERT OR REPLACE INTO {table} "
                   "(resource,kind,reachable,reason,fix,command,ts,source,notified_ts) VALUES (?,?,?,?,?,?,?,?,?)",
                   (lane, "lane", 0, reason, fix, cmd, now.isoformat(timespec="seconds"), "event",
                    prev[2] if prev else None))
        db.commit()
    if not sustained:
        return                                       # a LONE down = a suspected blip → recorded, NOT alarmed
    _notify_lane_health_event(db, "lane", lane, now, prev[2] if prev else None,
                              "spendguard: lane %s down" % lane,
                              fix or "run: spendguard reliability --run --remediate")


@best_effort_ledger_function
def note_lane_ok(lane, *, auth_only=False):
    """RECOVERY signal: a lane just SERVED a call successfully (adapters._lane_note_ok) → any outage is over. Clear an
    down row (reachable=1) so the receipt stops surfacing it. A served call supersedes an older sweep as well as an
    event. A positive authentication check only resolves a confirmed auth event; it does not prove a call can serve."""
    import datetime
    import spendguard.manage.admission.admission_accessors as budget
    db = _health_db()
    with budget.resolve__lock():
        prev = _health_current_event_row(db, "lane", lane)
        if prev and prev[0] == 0 and (not auth_only or prev[1] == "event-auth"):
            table = "lane_health_v2" if _health_legacy_schema(db) else "lane_health"
            db.execute(f"INSERT OR REPLACE INTO {table} "
                       "(resource,kind,reachable,reason,fix,command,ts,source,notified_ts,failure_kind) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (lane, "lane", 1, None, prev[3], prev[4],
                        datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                        "event-recovered", prev[2], prev[7]))
        db.commit()


@best_effort_ledger_function
def note_lane_auth_down(lane, cmd="", sustained_only=True):
    """A lane's OWN auth-status command reported LOGGED OUT on the call path (lanes.lane_auth_status). That signal
    RACES the plan CLI's periodic auth.json refresh-rewrite: under concurrent lane load (bulk fan-outs) the file is
    momentarily absent/unreadable and the status check returns a FALSE logout while the long-lived ACCESS token is in
    fact valid — measured 2026-10-16: codex's id_token expires hourly but `codex exec`/`login status` keep succeeding
    on the 10-day access token, and the 231 metered fallovers since 2026-10-01 cluster in tight same-minute bursts
    during honestreview concurrent fan-outs, never a real logout. Firing the user toast on the FIRST such dip was the
    recurring false 'codex lane LOGGED OUT (re-login)' banner.

    So a LONE auth-down is a SUSPECTED refresh-race blip: we RECORD it (the receipt surfaces it; source 'event-auth',
    so note_lane_ok CLEARS it on the lane's next successful call) but do NOT notify the user. We ALARM only on a
    SUSTAINED logout — the row was ALREADY an unresolved event-auth down (reachable=0) and the lane reported logged-out
    AGAIN with no success clearing it between, i.e. a real logout that keeps billing the metered API until re-login.
    This mirrors note_lane_down's proven anti-flap rule: a pure STATE read of the SHARED row (cross-process correct),
    never a clock. `sustained_only=False` lets an AUTHORITATIVE, non-racy caller (a deliberate sweep) notify on first
    detection; the sole event-path caller (adapters._call_once) uses the default. Throttled by notified_ts. $0, no
    LLM. NEVER raises — this rides the call path."""
    import datetime
    from ... import lane_registry
    import spendguard.manage.admission.admission_accessors as budget
    now = datetime.datetime.now(datetime.timezone.utc)
    cmd = cmd or str((lane_registry.lane_spec(lane) or {}).get("relogin_cmd") or "")
    fix = "re-login to restore the $0 plan lane (its calls bill the metered API until you do)" + (f": {cmd}" if cmd else "")
    db = _health_db()
    with budget.resolve__lock():
        prev = _health_current_event_row(db, "lane", lane)
    # SUSTAINED = the row is ALREADY an unresolved auth-down (a real success via note_lane_ok, or a sweep, would
    # have cleared it) -> the lane reported logged-out AGAIN without recovering = a real logout, not a refresh-race
    # blip. A pure STATE read of the shared row, not a time/magnitude cutoff - identical to note_lane_down.
    sustained = bool(prev and prev[0] == 0 and (prev[1] or "") == "event-auth")
    with budget.resolve__lock():                               # RECORD always - the operator receipt surfaces even a lone auth-down
        table = "lane_health_v2" if _health_legacy_schema(db) else "lane_health"
        db.execute(f"INSERT OR REPLACE INTO {table} "
                   "(resource,kind,reachable,reason,fix,command,ts,source,notified_ts) VALUES (?,?,?,?,?,?,?,?,?)",
                   (lane, "lane", 0, "logged out (auth/token expired)", fix, cmd,
                    now.isoformat(timespec="seconds"), "event-auth", prev[2] if prev else None))
        db.commit()
    if sustained_only and not sustained:
        return                                       # a LONE auth-down = suspected refresh-race blip -> recorded, NOT alarmed
    last = None
    if prev and prev[2]:
        try:
            last = datetime.datetime.fromisoformat(prev[2])
        except Exception:
            last = None
    if last is None or (now - last).total_seconds() >= _EVENT_NOTIFY_THROTTLE_S:
        _notify_macos("spendguard: %s lane LOGGED OUT" % lane, fix)
        with budget.resolve__lock():
            db.execute(f"UPDATE {table} SET notified_ts=? WHERE resource=? AND kind=?",
                       (now.isoformat(timespec="seconds"), lane, "lane"))
            db.commit()







# Telemetry cache write, NOT a money mutation: caches the reachability sweep so the receipt + notifier read it for
# $0. Must be best-effort like its sibling telemetry writers — under ledger-writer contention (warm daemon + MCP
# server + a commit hook all hitting the writer) a serialize_ledger_function raised LedgerQueryDeadline uncaught out
# of the CLI health path (768) and stalled a commit chain. A telemetry write failing must warn-once, never crash its
# caller. Durable spend/money writers stay serialize_ledger_function (the whole point of the two-decorator split).
def _record_health_persistence_failure(error):
    collector = _HEALTH_WRITE_REASON_SINK.get()
    if collector is not None:
        collector.record_health_cause("unreviewed", "health write", f"health write failed: {type(error).__name__}: {error}", error)


def _persist_health_with_reasons(result, actions, reasons):
    token = _HEALTH_WRITE_REASON_SINK.set(reasons)
    try:
        return _persist_health(result, actions)
    finally:
        _HEALTH_WRITE_REASON_SINK.reset(token)


@best_effort_ledger_function(failure_result=False, failure_observer=_record_health_persistence_failure)
def _persist_health(sweep_result, acts=None):
    """Record the last check's reachability (+ any remediation fixes) so the RECEIPT and the notifier can read it
    with NO new sweep — that is what lets a red lane surface in every conversation for $0. One row per resource.

    A sweep is AUTHORITATIVE for REACHABILITY (source=sweep, clears an event row too), but it must NOT clobber a
    cached remediation fix/command (paid, from a prior --remediate) with NULL just because THIS plain sweep carried
    no acts: a resource with the same failure reason keeps its known fix until a fresh remediation replaces it; a
    resource that RECOVERED clears its fix (a healthy lane has no fix). So fix loss is impossible from a bare sweep."""
    import datetime
    import spendguard.manage.admission.admission_accessors as budget
    fixes = {(a["kind"], a["resource"]): a for a in (acts or [])}
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    db = _health_db()
    with budget.resolve__lock():
        legacy = _health_legacy_schema(db)
        health_table = "lane_health_v2" if legacy else "lane_health"
        prior = {(r[1], r[0]): (r[2], r[3], r[4]) for r in db.execute(
            "SELECT resource, kind, fix, command, reason FROM lane_health").fetchall()}
        if legacy:
            prior.update({(r[1], r[0]): (r[2], r[3], r[4]) for r in db.execute(
                "SELECT resource, kind, fix, command, reason FROM lane_health_v2").fetchall()})

    def _health_row(res, kind, d, cause):
        reachable = cause["kind"] == "ok"
        if reachable:
            fix = cmd = None                             # healthy → clear any stale fix (a reachable lane needs none)
        else:
            f = fixes.get((kind, res), {})
            _pf, _pc, prior_reason = prior.get((kind, res), (None, None, None))
            if prior_reason != d.get("reason"):
                _pf = _pc = None
            fix = f.get("fix") if f.get("fix") is not None else _pf
            cmd = f.get("command") if f.get("command") is not None else _pc
        return (res, kind, 1 if reachable else 0, d.get("reason"), fix, cmd, ts, "sweep", None,
                d.get("failure_kind"))

    entries = [(resource, kind, data) for kind, group in (("lane", "lanes"), ("metered", "metered"))
               for resource, data in (sweep_result.get(group) or {}).items()]
    classified = []
    for resource, kind, data in entries:
        causes = data.get("causes")
        if not causes and "causes" not in sweep_result:
            causes = [_health_probe_cause(kind, resource, data)]
        causes = causes or []
        cause = next((item for item in causes if item["kind"] in ("ok", "failure")), None)
        if cause is None:
            cause = next((item for item in causes if item["kind"] == "unreviewed"), None)
        if cause is not None:
            classified.append((resource, kind, data, cause))
    measured = [(resource, kind, data, cause) for resource, kind, data, cause in classified
                if cause["kind"] in ("ok", "failure")]
    unmeasured = [(resource, kind, data) for resource, kind, data, cause in classified
                  if cause["kind"] == "unreviewed"]
    attempts = [(resource, kind, ts) for resource, kind, _ in unmeasured]
    attempt_reasons = [(resource, kind, data.get("reason"), _HEALTH_NO_PROBE_TARGET)
                       for resource, kind, data in unmeasured]
    rows = [_health_row(resource, kind, data, cause) for resource, kind, data, cause in measured]
    with budget.resolve__lock():
        attempt_table = "lane_health_unmeasured_v2" if legacy else "lane_health_unmeasured"
        reason_table = "lane_health_unmeasured_reason_v2" if legacy else "lane_health_unmeasured_reason"
        if legacy:
            touched = [(resource, kind) for resource, kind, _ in entries]
            reason_columns = {r[1] for r in db.execute("PRAGMA table_info(lane_health_unmeasured_reason)")}
            reason_kind = " AND r.kind=a.kind" if "kind" in reason_columns else ""
            preserved = {(resource, kind) for resource, kind, _, _ in attempt_reasons if db.execute(
                "SELECT 1 FROM lane_health_unmeasured a "
                "JOIN lane_health_unmeasured_reason r ON r.resource=a.resource" + reason_kind +
                " WHERE a.resource=? AND a.kind=? AND r.reason=? AND NOT EXISTS "
                "(SELECT 1 FROM lane_health_unmeasured_v2 n WHERE n.resource=a.resource AND n.kind=a.kind)",
                (resource, kind, _HEALTH_NO_PROBE_TARGET)).fetchone()}
            attempt_reasons = [(resource, kind, _HEALTH_NO_PROBE_TARGET if (resource, kind) in preserved else reason, sticky)
                               for resource, kind, reason, sticky in attempt_reasons]
            if "kind" in reason_columns:
                db.executemany("DELETE FROM lane_health_unmeasured_reason WHERE resource=? AND kind=?", touched)
            else:
                db.executemany("DELETE FROM lane_health_unmeasured_reason WHERE resource=? AND EXISTS "
                               "(SELECT 1 FROM lane_health_unmeasured WHERE resource=? AND kind=?) AND NOT EXISTS "
                               "(SELECT 1 FROM lane_health_unmeasured WHERE resource=? AND kind!=?)",
                               [(resource, resource, kind, resource, kind) for resource, kind in touched])
            db.executemany("DELETE FROM lane_health_unmeasured WHERE resource=? AND kind=?", touched)
        db.executemany(f"INSERT OR REPLACE INTO {attempt_table} (resource,kind,ts) VALUES (?,?,?)", attempts)
        db.executemany("INSERT OR REPLACE INTO lane_health_latest_attempt_reason (resource,kind,reason) VALUES (?,?,?)",
                       [(resource, kind, data.get("reason")) for resource, kind, data in unmeasured])
        db.executemany(f"INSERT INTO {reason_table} (resource,kind,reason) VALUES (?,?,?) "
                       f"ON CONFLICT(kind,resource) DO UPDATE SET reason=excluded.reason "
                       f"WHERE {reason_table}.reason != ?", attempt_reasons)
        keys = [(resource, kind) for resource, kind, _, _ in measured]
        db.executemany(f"DELETE FROM {attempt_table} WHERE resource=? AND kind=?", keys)
        db.executemany(f"DELETE FROM {reason_table} WHERE resource=? AND kind=?", keys)
        db.executemany("DELETE FROM lane_health_latest_attempt_reason WHERE resource=? AND kind=?", keys)
        db.executemany(f"INSERT OR REPLACE INTO {health_table} "
                       "(resource,kind,reachable,reason,fix,command,ts,source,notified_ts,failure_kind) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        db.commit()
    return True


def health_reds(since_hours=LANE_HEALTH_FRESHNESS_HOURS, *, read_only=False, resources=None, include_success=False):
    """Read current health records, optionally without mutation or suppressed errors."""
    import sys
    from .health_read_only import _route_health_reds_impl
    from spendguard.platform import platform_accessors
    return _route_health_reds_impl(sys.modules[__name__], platform_accessors, since_hours,
                                   read_only=read_only, resources=resources, include_success=include_success)


@best_effort_ledger_function
def _prune_superseded_lane_health(recovered, stale, stale_lanes):
    import spendguard.manage.admission.admission_accessors as budget
    db = _health_db()
    with budget.resolve__lock():
        legacy = _health_legacy_schema(db)
        if not legacy:
            db.executemany("UPDATE lane_health SET reachable=1 WHERE resource=? AND kind='lane' AND source='event'",
                           [(r,) for r in recovered])
            for kind, resources in (("metered", stale), ("lane", stale_lanes)):
                db.executemany("DELETE FROM lane_health WHERE resource=? AND kind=? AND source='sweep'",
                               [(r, kind) for r in resources])
        else:
            for kind, resources, source in (("lane", recovered, "event"), ("metered", stale, "sweep"),
                                             ("lane", stale_lanes, "sweep")):
                for resource in resources:
                    previous = _health_current_event_row(db, kind, resource)
                    if not previous or previous[1] != source:
                        continue
                    reachable = 1 if source == "event" else None
                    db.execute("INSERT OR REPLACE INTO lane_health_v2 "
                               "(resource,kind,reachable,reason,fix,command,ts,source,notified_ts,failure_kind) "
                               "VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (resource, kind, reachable, previous[5], previous[3], previous[4], previous[6],
                                source if reachable else "superseded", previous[2], previous[7]))
        db.commit()


def metered_key_ok(provider, since_hours=48):
    """Cached ($0) RAW-METERED-KEY liveness for a provider: True (a recent `health --run` verified the raw key by
    reaching the METERED API itself — not a subscription lane), False (it failed — e.g. AuthenticationError on a
    stale/rotated key), or None (no recent check → UNKNOWN; never assume valid). DISTINCT from 'reachable by some
    route': sweep records a metered row's `reachable` as KEY-verified (reached AND served_by_metered_api), so a
    lane-routed probe can never green-light a stale key. A metered_only consumer (e.g. honestreview's validate/refute
    validators, which must ride the raw metered API for a concurrency-invariant verdict) preflights THIS before
    spending on validators that would otherwise all 401 at runtime."""
    import datetime
    import spendguard.manage.admission.admission_accessors as budget
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=since_hours)).isoformat(timespec="seconds")
    try:
        _health_db()
        with config.ledger_op(budget.BUDGET_AUXILIARY_POOL_KEY,
                              budget.resolve__ensure_budget_auxiliary_read_schema) as db, budget.resolve__lock():
            from .health_read_only import _health_snapshot_overlay
            snapshot = _health_snapshot_overlay(db, "lane_health")
            legacy = _health_legacy_schema(db)
            attempt_table = "lane_health_unmeasured_v2" if legacy else "lane_health_unmeasured"
            reason_table = "lane_health_unmeasured_reason_v2" if legacy else "lane_health_unmeasured_reason"
            attempt = db.execute(f"SELECT r.reason FROM {attempt_table} a LEFT JOIN {reason_table} r "
                                 "ON r.resource=a.resource AND r.kind=a.kind "
                                 "WHERE a.resource=? AND a.kind='metered'", (provider,)).fetchone()
            if legacy and not attempt:
                columns = {r[1] for r in db.execute("PRAGMA table_info(lane_health_unmeasured_reason)")}
                kind_join = " AND r.kind=a.kind" if "kind" in columns else ""
                attempt = db.execute("SELECT r.reason FROM lane_health_unmeasured a "
                                     "LEFT JOIN lane_health_unmeasured_reason r ON r.resource=a.resource" + kind_join +
                                     " WHERE a.resource=? AND a.kind='metered'", (provider,)).fetchone()
            if attempt and attempt[0] == _HEALTH_NO_PROBE_TARGET:
                return None
            row = db.execute(f"SELECT reachable FROM {snapshot} WHERE resource=? AND kind='metered' AND ts>=? "
                             "AND reachable IS NOT NULL LIMIT 1", (provider, cutoff)).fetchone()
        return bool(row[0]) if row else None
    except Exception:
        return None                                        # a health read must NEVER break a caller (fail to UNKNOWN)


from spendguard.platform import platform_accessors as _health_platform_accessors
launchd_receipt_health = _health_platform_accessors.resolve_launchd_receipt_health


def _observed_health_read_failure(error, reasons):
    initial = f"health read failed: {error!r}"
    if reasons is not None:
        reasons.record_health_cause("unreviewed", "health read", initial, error)
    detail = f"{type(error).__name__}: {error}"
    if reasons is not None:
        reasons.enrich_sweep_reason(initial, f"health read failed: {detail}")
    return detail


def _read_health_alert_snapshot(stale_hours, reasons=None):
    """Keep failed health reads distinct from an empty, successful snapshot."""
    import sys
    from .health_read_only import _route_health_reds_impl, _read_stale_healthy_snapshot, _read_unmeasured_health_attempts
    from spendguard.platform import platform_accessors

    try:
        reds = _route_health_reds_impl(sys.modules[__name__], platform_accessors, None, read_only=True)
        return reds, _read_stale_healthy_snapshot(float(stale_hours)) + _read_unmeasured_health_attempts(), None
    except Exception as error:
        return [], [], _observed_health_read_failure(error, reasons)


def health_alert():
    """A ONE-LINE receipt alert when a lane/provider is down (from the last check), or None. Rides the receipt that
    already prints every turn, so 'which login do I fix' reaches every conversation without a new sweep. $0."""
    import datetime
    stale_hours = config._cfg_get("reliability", "health_stale_hours", HEALTH_STALE_DEFAULT_HOURS)
    reds = health_reds()
    all_reds, stale_healthy, read_error = _read_health_alert_snapshot(stale_hours)
    if read_error:
        return f"⚠ spendguard: UNREVIEWED — health read failed: {read_error}"
    known = {(r.get("kind"), r["resource"]) for r in reds}
    reds += [r for r in all_reds if (r.get("kind"), r["resource"]) not in known]
    unmeasured_attempts = [r for r in stale_healthy if r.get("unmeasured_attempt")]
    unmeasured_resources = {(r.get("kind"), r["resource"]) for r in unmeasured_attempts}
    reds = [r for r in reds if (r.get("kind"), r["resource"]) not in unmeasured_resources]
    reds += [r for r in stale_healthy if r.get("unmeasured_attempt") or
             ((r.get("kind"), r["resource"]) not in known and (r.get("kind"), r["resource"]) not in unmeasured_resources)]
    if not reds:
        return None
    unmeasured = [r for r in reds if r.get("reason") == "overall deadline exceeded" or r.get("unmeasured_attempt")]
    stale = []
    for row in reds:
        try:
            age = datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
            row["age_hours"] = max(0, int(age.total_seconds() / 3600))
            if age.total_seconds() > float(stale_hours) * 3600:
                stale.append(row)
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
    if unmeasured or stale:
        parts = []
        for row in reds:
            if row.get("unmeasured_attempt"):
                label = "not measured (no probe target)" if row.get("conservative_reason") == _HEALTH_NO_PROBE_TARGET else "not measured (deadline)"
                if row.get("last_reachable") is not None:
                    label += "; last reported " + ("healthy" if row["last_reachable"] else "unreachable")
                label += f"; latest attempt: {row['attempt_reason']} at {row['attempt_ts']}"
            elif row.get("healthy_snapshot"):
                label = "last reported healthy"
            elif row in unmeasured:
                label = "not measured (deadline)"
            elif row.get("failure_kind") in ("client_bug", "indeterminate"):
                label = "not healthy"
            else:
                label = "last reported unreachable" if row in stale else "unreachable"
            if row in stale:
                label += ", stale"
            if "age_hours" in row:
                label += f", {row['age_hours']}h old"
            parts.append(f"{row['resource']}: {label}")
        return "⚠ spendguard: " + "; ".join(parts)
    tip = next((r for r in reds if r.get("fix")), None)
    client_bug_count = sum(r.get("failure_kind") == "client_bug" for r in reds)
    indeterminate_count = sum(r.get("failure_kind") == "indeterminate" for r in reds)
    conditions = []
    if client_bug_count:
        conditions.append("%d adapter/client bug(s)" % client_bug_count)
    if indeterminate_count:
        conditions.append("%d indeterminate failure(s) (cannot attribute to provider vs client)" % indeterminate_count)
    condition = "not healthy; " + ", ".join(conditions) if conditions else "unreachable"
    head = "⚠ spendguard: %d resource(s) %s (%s)" % (
        len(reds), condition,
        ", ".join(r["resource"] for r in reds[:4]) + ("…" if len(reds) > 4 else ""))
    if tip:
        head += " — %s: %s" % (tip["resource"], tip["fix"]) + (" [%s]" % tip["command"] if tip.get("command") else "")
    else:
        head += " — run `spendguard reliability --run --remediate` for the fix"
    return head




def _attach_deadline_prior_results(result, reasons=None):
    """Add previous real measurements to aborted sweep results, retaining their timestamps."""
    import datetime
    from .health_read_only import _read_deadline_prior_measurements

    pending = [(kind, resource, row) for kind, group in (("lane", "lanes"), ("metered", "metered"))
               for resource, row in result[group].items()
               if row.get("reason") == "overall deadline exceeded"]
    try:
        prior = _read_deadline_prior_measurements([(kind, resource) for kind, resource, _ in pending])
    except Exception as error:
        return _observed_health_read_failure(error, reasons)
    now = datetime.datetime.now(datetime.timezone.utc)
    for kind, resource, row in pending:
        if (kind, resource) in prior:
            measurement = prior[kind, resource]
            try:
                measurement["age_hours"] = max(0, int((now - datetime.datetime.fromisoformat(
                    measurement["ts"].replace("Z", "+00:00"))).total_seconds() / 3600))
            except (AttributeError, TypeError, ValueError):
                pass
            row["last_measurement"] = measurement


def _deadline_prior_text(row):
    measurement = row.get("last_measurement")
    if not measurement:
        return ""
    label = "healthy" if measurement["reachable"] else "unreachable"
    age = f", {measurement['age_hours']}h old" if "age_hours" in measurement else ""
    return f"; last reported {label}{age}"


def _print_reliability_sweep_results(res):
    counts = {}
    for group, heading in (("lanes", "LANE reachability ($0 subscription)"),
                           ("metered", "METERED raw-key liveness (metered_only — the KEY authenticates, never a lane)")):
        print(f"\n  {heading}:")
        counts[group] = 0
        for resource, row in sorted(res[group].items()):
            causes = row.get("causes") or [_health_probe_cause(group, resource, row)]
            outcome = derive_health_outcome(causes)
            counts[group] += outcome["outcome"] == "ok" and bool(row.get("reachable"))
            detail = str(row.get("reason") or "")
            if detail == "overall deadline exceeded":
                detail = "not measured (deadline)" + _deadline_prior_text(row)
            elif detail == _HEALTH_NO_PROBE_TARGET:
                detail = "not measured"
            model = f" {str(row.get('model') or ''):26}" if group == "metered" else ""
            if group == "metered" and outcome["outcome"] == "ok" and row.get("reachable"):
                detail = f"cost=${(row.get('cost') or 0):.6f} exec={row.get('executor')}"
            print(f"    {resource:12} {outcome['label']}{model} {detail}"
                  + (f"  ({row.get('latency')}s)" if row.get("latency") else ""))
    print(f"\n  {counts['lanes']}/{len(res['lanes'])} lanes reachable + "
          f"{counts['metered']}/{len(res['metered'])} metered raw keys verified.")


def main(argv=None):
    argv = list(argv or [])
    shared_reasons = SweepReasonAccumulator()
    run = registered_cli_option_token('reliability/--run') in argv
    if registered_cli_option_token('reliability/--json') in argv:                                 # machine-readable status of every lane + metered provider
        import json as _json
        result = sweep(run=run, reasons=shared_reasons)
        if result.get("setup_error"):
            sweep_outcome(result, reasons=shared_reasons)
            print(_json.dumps(result, indent=2))
            return result["exit_code"]
        stale_hours = config._cfg_get("reliability", "health_stale_hours", HEALTH_STALE_DEFAULT_HOURS)
        read_error = _read_health_alert_snapshot(stale_hours, reasons=shared_reasons)[2] if run else None
        if run and not read_error:
            read_error = _attach_deadline_prior_results(result, reasons=shared_reasons)
        write_failed = run and _persist_health_with_reasons(result, None, shared_reasons) is False
        sweep_outcome(result, read_error=read_error, write_failed=write_failed, reasons=shared_reasons)
        if read_error:
            result["health_read_error"] = read_error
        if write_failed:
            result["health_write_error"] = "health write failed; results were not persisted"
        print(_json.dumps(result, indent=2))
        return result["exit_code"]
    setup_token = _SWEEP_SETUP_REASON_SINK.set(shared_reasons)
    try:
        est = sweep_estimate()
    except Exception as exc:
        shared_reasons.record_health_cause("unreviewed", "setup", f"setup failed: {type(exc).__name__}: {exc}", exc)
        result = {"lanes": {}, "metered": {}}
        sweep_outcome(result, reasons=shared_reasons)
        print(f"⚠ {result['label']} — {'; '.join(result['outcome_reasons'])}.")
        return result["exit_code"]
    finally:
        _SWEEP_SETUP_REASON_SINK.reset(setup_token)
    print(f"Reliability sweep — {est['n_lanes']} lanes ($0 probe) + {est['n_metered']} metered providers "
          f"(estimate ~${est['metered_cost']:.4f} total, tiny per-provider):")
    for prov, mid, c in est["rows"]:
        cost = f"~${c:.5f}" if c is not None else "cost unknown"
        print(f"  metered {prov:10} {str(mid or ''):28} {cost}")
    if not run:
        if shared_reasons.snapshot_sweep_reasons():
            print(f"  ⚠ {'; '.join(shared_reasons.snapshot_sweep_reasons())}.")
        print("\n  estimate only — re-run `spendguard reliability --run` to execute the live sweep.")
        estimate_result = {"causes": [], "lanes": {}, "metered": {}}
        sweep_outcome(estimate_result, reasons=shared_reasons)
        print(f"  {estimate_result['label']}.")
        return estimate_result["exit_code"]
    deadline = time.monotonic() + HEALTH_OVERALL_DEADLINE_S
    res = sweep(run=True, deadline=deadline, reasons=shared_reasons)
    if res.get("setup_error"):
        sweep_outcome(res, reasons=shared_reasons)
        print(f"\n  ⚠ {res['label']} — {'; '.join(res['outcome_reasons'])}.")
        return res["exit_code"]
    stale_hours = config._cfg_get("reliability", "health_stale_hours", HEALTH_STALE_DEFAULT_HOURS)
    read_error = _read_health_alert_snapshot(stale_hours, reasons=shared_reasons)[2]
    if not read_error:
        read_error = _attach_deadline_prior_results(res, reasons=shared_reasons)
    if registered_cli_option_token('reliability/--remediate') in argv:
        from . import measurement_accessors
        measurement_accessors.resolve_refresh_lane_servability(reprobe=True)
    _print_reliability_sweep_results(res)
    acts = None
    if registered_cli_option_token('reliability/--remediate') in argv:                            # tell the user EXACTLY what to fix for each down resource
        acts = remediate(res, deadline=deadline, reasons=shared_reasons)         # agentic + cached — $0 when all healthy, only pays for NEW failures
    if any(action.get("timed_out") for action in (acts or [])):
        shared_reasons.record_health_cause("unreviewed", "remediation", "Remediation did not finish before the health deadline")
    write_failed = _persist_health_with_reasons(res, acts, shared_reasons) is False  # cache for the receipt and notifier
    final_outcome = sweep_outcome(res, read_error=read_error, write_failed=write_failed, reasons=shared_reasons)
    detail = f" — {'; '.join(res['outcome_reasons'])}" if res["outcome_reasons"] else ""
    print(f"\n  {res['label']}{detail}.")
    if registered_cli_option_token('reliability/--remediate') in argv:
        if not acts and final_outcome in ("ok", "warn") and all(
            row.get("reachable") for group in ("lanes", "metered") for row in res[group].values()
        ):
            print("\n  ✅ ALL HEALTHY — no action needed.")
        elif acts:
            print(f"\n  🔧 ACTION NEEDED ({len(acts)}):")
            for a in acts:
                print(f"    [{a['kind']}] {a['resource']}: {a.get('issue')}")
                print(f"        → {a.get('fix')}" + (f"    ·    run: {a['command']}" if a.get("command") else ""))
        else:
            print(f"\n  ⚠ {res['label']} — health or remediation did not complete.")
    if not write_failed and registered_cli_option_token('reliability/--notify') in argv:                               # macOS push on any red (for the SCHEDULED, headless run)
        reds = [row for row in health_reds() if row.get("reason") != "overall deadline exceeded"]
        if reds:
            _notify_macos("spendguard: %d lane/API down" % len(reds),
                          (reds[0].get("fix") or "run: spendguard reliability --run --remediate")
                          + " — " + ", ".join(r["resource"] for r in reds[:5]))
    return res["exit_code"]



_EVENT_NOTIFY_THROTTLE_S = 1800          # per-lane: notify on a mid-use failure at most once per 30 min (no spam)


def _health_legacy_schema(db):
    """Old tables keyed only by resource require the kind-qualified overlay."""
    return any(
        {row[1] for row in db.execute(f"PRAGMA table_info({table})") if row[5]} != {"kind", "resource"}
        for table in ("lane_health", "lane_health_unmeasured", "lane_health_unmeasured_reason")
    )


def _health_current_event_row(db, kind, resource):
    """Read a single event state, preferring its qualified replacement."""
    tables = ("lane_health_v2", "lane_health") if _health_legacy_schema(db) else ("lane_health",)
    for table in tables:
        row = db.execute(f"SELECT reachable,source,notified_ts,fix,command,reason,ts,failure_kind "
                         f"FROM {table} WHERE kind=? AND resource=?", (kind, resource)).fetchone()
        if row:
            return row
    return None


def _health_db():
    import spendguard.manage.admission as budget
    if current_ledger_writer_connection() is None:
        run_ledger_write(_health_db)
        return budget.resolve__ledger_db()
    db = budget.resolve__ledger_db()
    with budget.resolve__lock():
        db.execute("CREATE TABLE IF NOT EXISTS lane_health "
                   "(resource TEXT, kind TEXT, reachable INTEGER, reason TEXT, fix TEXT, command TEXT, "
                   "ts TEXT, source TEXT, notified_ts TEXT, PRIMARY KEY(kind,resource))")
        db.execute("CREATE TABLE IF NOT EXISTS lane_health_unmeasured "
                   "(resource TEXT, kind TEXT, ts TEXT, PRIMARY KEY(kind,resource))")
        db.execute("CREATE TABLE IF NOT EXISTS lane_health_unmeasured_reason "
                   "(resource TEXT, kind TEXT, reason TEXT, PRIMARY KEY(kind,resource))")
        db.execute("CREATE TABLE IF NOT EXISTS lane_health_latest_attempt_reason "
                   "(resource TEXT, kind TEXT, reason TEXT, PRIMARY KEY(kind,resource))")
        cols = [r[1] for r in db.execute("PRAGMA table_info(lane_health)")]
        for c in ("source", "notified_ts", "failure_kind"):  # migrate tables created before typed health failures
            if c not in cols:
                db.execute(f"ALTER TABLE lane_health ADD COLUMN {c} TEXT")
        if _health_legacy_schema(db):
            db.execute("CREATE TABLE IF NOT EXISTS lane_health_v2 "
                       "(resource TEXT, kind TEXT, reachable INTEGER, reason TEXT, fix TEXT, command TEXT, "
                       "ts TEXT, source TEXT, notified_ts TEXT, failure_kind TEXT, PRIMARY KEY(kind,resource))")
            db.execute("CREATE TABLE IF NOT EXISTS lane_health_unmeasured_v2 "
                       "(resource TEXT, kind TEXT, ts TEXT, PRIMARY KEY(kind,resource))")
            db.execute("CREATE TABLE IF NOT EXISTS lane_health_unmeasured_reason_v2 "
                       "(resource TEXT, kind TEXT, reason TEXT, PRIMARY KEY(kind,resource))")
        db.commit()
    return db


@best_effort_ledger_function
def note_lane_model_shift(lane, model, diagnosis):
    """A specific (lane, MODEL) that USED TO serve has shifted to a wall of transport errors (lane_servability
    detected it) → record it LOUD + alarm. DISTINCT from note_lane_auth_down (the whole lane logged out) and
    note_lane_down (a generic lane miss): the lane is still UP for its other models — only this one id died (a plan
    dropped it, the provider dropped it, or it was renamed). So the health row is keyed on `lane:model`, kind
    'lane-model', NOT the lane — it must not make a working lane read as unreachable. `diagnosis` is the one-line
    actionable fix (built by lane_servability from the /models cross-check). Source 'event-shift' so health_reds
    surfaces it on the receipt and the self-heal branch (which keys on kind 'lane' event rows) leaves it alone; it
    ages out of the receipt via health_reds' since_hours once the failures stop. macOS notify throttled by
    notified_ts. $0, no LLM. NEVER raises."""
    import datetime
    import spendguard.manage.admission as budget
    now = datetime.datetime.now(datetime.timezone.utc)
    resource = f"{lane}:{model}"
    db = _health_db()
    with budget.resolve__lock():
        prev = _health_current_event_row(db, "lane-model", resource)
        table = "lane_health_v2" if _health_legacy_schema(db) else "lane_health"
        db.execute(f"INSERT OR REPLACE INTO {table} "
                   "(resource,kind,reachable,reason,fix,command,ts,source,notified_ts) VALUES (?,?,?,?,?,?,?,?,?)",
                   (resource, "lane-model", 0, "served shift (model stopped serving on this lane)", diagnosis,
                    None, now.isoformat(timespec="seconds"), "event-shift", prev[2] if prev else None))
        db.commit()
    _notify_lane_health_event(db, "lane-model", resource, now, prev[2] if prev else None,
                              "spendguard: %s stopped serving %s" % (lane, model), diagnosis)


@best_effort_ledger_function
def note_lane_model_ok(lane, model):
    """Clear a (lane, MODEL) served-shift alert (note_lane_model_shift) when that model SERVES AGAIN — the recovery
    side of the shift detector, called by lane_servability.reprobe_rejected after a successful recovery probe. A
    single conditional UPDATE on the shared lane:model row (source 'event-shift'); a no-op when none is open. This is
    what lets a transient outage that was recorded as a drop (gpt-5.6-sol 2026-10-06, then recovered) clear its banner
    once it answers again. NEVER raises."""
    import datetime
    import spendguard.manage.admission as budget
    db = _health_db()
    with budget.resolve__lock():
        resource = f"{lane}:{model}"
        prev = _health_current_event_row(db, "lane-model", resource)
        if prev and prev[0] == 0 and prev[1] == "event-shift":
            table = "lane_health_v2" if _health_legacy_schema(db) else "lane_health"
            db.execute(f"INSERT OR REPLACE INTO {table} "
                       "(resource,kind,reachable,reason,fix,command,ts,source,notified_ts,failure_kind) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (resource, "lane-model", 1, None, prev[3], prev[4],
                        datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                        "event-shift-recovered", prev[2], prev[7]))
        db.commit()

def _notify_macos(title, message):
    """Best-effort macOS notification (osascript). Silent no-op off macOS or if osascript is absent — a notifier
    must never break the check."""
    try:
        import subprocess
        subprocess.run(["osascript", "-e",
                        'display notification %s with title %s' % (json.dumps(message), json.dumps(title))],
                       capture_output=True, timeout=10)
    except Exception:
        pass



def _notify_lane_health_event(db, kind, resource, now, previous_timestamp, title, message):
    import datetime
    import spendguard.manage.admission as budget
    last = None
    if previous_timestamp:
        try:
            last = datetime.datetime.fromisoformat(previous_timestamp)
        except Exception:
            last = None
    if last is None or (now - last).total_seconds() >= _EVENT_NOTIFY_THROTTLE_S:
        _notify_macos(title, message)
        with budget.resolve__lock():
            table = "lane_health_v2" if _health_legacy_schema(db) else "lane_health"
            db.execute(f"UPDATE {table} SET notified_ts=? WHERE resource=? AND kind=?",
                       (now.isoformat(timespec="seconds"), resource, kind))
            db.commit()

def persist_lane_rejection_evidence(lane, model, result, providers, minimum, since, audit_merge):
    """Record structured evidence and mark only after the configured confirmation count."""
    from spendguard.store.call_corpus import call_corpus_accessors as corpus
    from ...store.reference_data import reference_data_accessors
    provider = providers.get(lane)
    code = result["error_code"]
    corpus.resolve_calls_record_call(provider=provider, model=model, kind="subscription", cost=0.0,
                                     executor=lane, intent="spendguard:lane-rejection-evidence",
                                     outcome="structured_model_unavailable", provider_error=str(code))
    outcomes = corpus.resolve_calls_lane_model_outcomes(lane, since=since)
    count = outcomes.get(model, {}).get("by_outcome", {}).get("structured_model_unavailable", 0)
    if count < minimum:
        return False
    rejected = set(reference_data_accessors.resolve_lane_unserved_ids(lane) or [])
    if model not in rejected:
        audit_merge(lane, [], sorted(rejected | {model}))
    return True


ACCEPTANCE_INTENT = "spendguard:release-acceptance"
ACCEPTANCE_SINGLE_SEND_RETRIES = 0
_ACCEPTANCE_SCRATCH_FILE = "notes.txt"
_ACCEPTANCE_PROOF_FILE = "proof.txt"
ACCEPTANCE_DEFAULT_DURATION_MARGIN = 1.0
ACCEPTANCE_TRUNCATED_FINISH_REASONS = frozenset(("length", "max_tokens"))
ACCEPTANCE_PRIVATE_REPLY_SUFFIX = ".reply.txt"
ACCEPTANCE_PRIVATE_DIRECTORY_MODE = 0o700
ACCEPTANCE_PRIVATE_FILE_MODE = 0o600


def acceptance_provider_model(provider):
    """Resolve the same pinned metered target used by the release send path."""
    return acceptance_metered_model_choice(provider, _metered_target(provider))[0]


def acceptance_model_output_bound(model, provider=None):
    """Return a recorded output bound or the largest catalog bound for cost estimation."""
    from ...store.reference_data.model_catalog import (context_window, default_output_tokens,
                                                        highest_catalog_output_limit, published_ceiling)

    bounds = ((default_output_tokens(model), "vendor_default"),
              (published_ceiling(model), "published_ceiling"),
              (context_window(model), "context_window"))
    known = next(((value, label) for value, label in bounds
                  if isinstance(value, int) and not isinstance(value, bool) and value > 0), None)
    if known:
        return known
    for field in ("ceiling", "window"):
        estimate = highest_catalog_output_limit(provider, field)
        if estimate is not None:
            value, scope = estimate
            return value, f"estimated {field} from highest in {scope}; add a sourced catalog fact"
    return None, None


def acceptance_metered_model_choice(provider, configured_model):
    """Keep a bounded configured model, else minimize this vendor's combined input/output rate."""
    from ...store.reference_data.model_catalog import all_records, context_window, price_for_date_from_record

    if not configured_model or (context_window(configured_model) is not None
                                and acceptance_model_output_bound(configured_model, provider)[0] is not None):
        return configured_model, None
    candidates = []
    for identifier, record in all_records().items():
        if record.get("provider") != provider or record.get("retired_alias_of") or record.get("successor"):
            continue
        if (record.get("capabilities") or {}).get("mode") != "chat":
            continue
        model = record.get("metered_id") or identifier
        if context_window(model) is None:
            continue
        if acceptance_model_output_bound(model)[0] is None:
            continue
        price = price_for_date_from_record(record) or {}
        if isinstance(price.get("in_"), (int, float)) and isinstance(price.get("out"), (int, float)):
            candidates.append((price["in_"] + price["out"], price["out"], price["in_"], model))
    if not candidates:
        return configured_model, None
    selected = min(candidates)[3]
    return selected, (f"replaced configured {provider}:{configured_model} with {provider}:{selected}: "
                      "configured model lacks a catalog input window or output bound")


def acceptance_metered_target():
    """(provider, model) of the cheapest keyed OpenAI-compatible route, whose stream a check can cut off."""
    from ...store.reference_data import realtime_cost
    priced = []
    for provider, spec in _execution_accessors.PROVIDERS.items():
        model = acceptance_provider_model(provider) if spec["kind"] == "openai" and config.api_key(spec["key_env"]) else None
        if model:
            priced.append((realtime_cost(f"{provider}:{model}", _PROBE_IN, _PROBE_OUT), provider, model))
    return min(priced)[1:] if priced else None


def _acceptance_marker():
    import uuid
    return uuid.uuid4().hex


ACCEPTANCE_FOUR_DIGIT_MINIMUM = 1000
ACCEPTANCE_FOUR_DIGIT_MAXIMUM = 9999
ACCEPTANCE_NUMBER_UNITS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
                           "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
                           "eighteen", "nineteen")
ACCEPTANCE_NUMBER_TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
ACCEPTANCE_LONG_CALL_WORDING = ("Write {lines} numbered lines on the history of timekeeping, numbered from "
                                "{start} to {end}. Each line must start with its number and a period and contain one full "
                                "sentence of about twenty words on the topic. Use no tools.")


def acceptance_number_in_words(value):
    """Render a four-digit operand without putting digit-shaped answer cues in the question."""
    thousands, remainder = divmod(value, 1000)
    parts = [ACCEPTANCE_NUMBER_UNITS[thousands], "thousand"]
    hundreds, remainder = divmod(remainder, 100)
    if hundreds:
        parts.extend((ACCEPTANCE_NUMBER_UNITS[hundreds], "hundred"))
    if remainder >= 20:
        tens, units = divmod(remainder, 10)
        parts.append(ACCEPTANCE_NUMBER_TENS[tens])
        if units:
            parts.append(ACCEPTANCE_NUMBER_UNITS[units])
    elif remainder:
        parts.append(ACCEPTANCE_NUMBER_UNITS[remainder])
    return " ".join(parts)


def acceptance_answer_prompt(first, second):
    """The same natural-word question used for the call and its paid input bound."""
    return (f"What is the sum of {acceptance_number_in_words(first)} and "
            f"{acceptance_number_in_words(second)}? Reply with the number only.")


def acceptance_answer_prompt_maximum():
    """Longest possible prompt from the two random four-digit operands."""
    longest = max(range(ACCEPTANCE_FOUR_DIGIT_MINIMUM, ACCEPTANCE_FOUR_DIGIT_MAXIMUM + 1),
                  key=lambda number: len(acceptance_number_in_words(number)))
    return acceptance_answer_prompt(longest, longest)


def acceptance_long_call_wording_identity():
    """Stable identity of the requested output shape, independent of start and line count."""
    return hashlib.sha256(ACCEPTANCE_LONG_CALL_WORDING.encode("utf-8")).hexdigest()


def acceptance_cutoff_prompts(paragraphs):
    """The two exact metered prompts in the interrupted-call check."""
    return (f"Write {paragraphs} paragraphs on the history of timekeeping.",
            acceptance_cutoff_followup_prompt())


def acceptance_cutoff_followup_prompt():
    """The second paid call's question after the interrupted stream."""
    return "Reply with one word: ok."


def _acceptance_not_evaluated(detail):
    if isinstance(detail, dict):
        return {"state": "not_evaluated", "detail": detail["detail"],
                "evidence": {"vendor_reached": detail["vendor_reached"]}}
    return {"state": "not_evaluated", "detail": detail}


def _call_acceptance_route(request, prompt):
    """One call pinned to the requested route: (result, None), or (None, why this host cannot make it)."""
    from spendguard.manage.admission import LaneUnavailableRefusal
    options = {"timeout_s": request["arguments"]["timeout_s"], "intent": ACCEPTANCE_INTENT}
    route = request["route"]
    if request["route_kind"] == "plan_lane":
        from ...store.reference_data import lane_spec, route_lane_base
        from spendguard.generate.execution import acceptance_lane_served_model
        provider, requested_model = lane_spec(route)["provider"], route_lane_base(route)
        model, replacement_reason = acceptance_lane_served_model(provider, requested_model, route)
        options.update(executor=route, no_metered_fallback=True, no_substitution=True)
        missing = (f"unserved model on this lane: {requested_model}" if requested_model and not model else
                   f"no default model is configured for {route}")
    else:
        key_name = _execution_accessors.PROVIDERS[route]["key_env"]
        provider, model = route, acceptance_provider_model(route) if config.api_key(key_name) else None
        requested_model = model
        replacement_reason = None
        options.update(metered_only=True, retries=ACCEPTANCE_SINGLE_SEND_RETRIES,
                       no_substitution=True, base_fallback=False,
                       _conn_tries=ACCEPTANCE_SINGLE_SEND_RETRIES, _coalesce_eligible=False)
        missing = f"no key ({key_name}) or no priced model for {route}"
    if not model:
        return None, {"detail": missing, "vendor_reached": False}
    try:
        if request["route_kind"] == "metered_provider":
            from spendguard.manage.admission.billed_ceiling_scope import acceptance_single_send_scope
            with acceptance_single_send_scope():
                result = _execution_accessors.resolve_call(f"{provider}:{model}", prompt, **options)
        else:
            result = _execution_accessors.resolve_call(f"{provider}:{model}", prompt, **options)
        return {**result, "requested_model": f"{provider}:{requested_model}",
                "used_model": f"{provider}:{model}", "model_replacement_reason": replacement_reason}, None
    except LaneUnavailableRefusal as refusal:
        return None, f"{route} could not serve {provider}:{model}: {refusal}"


def _acceptance_route_problem(request, result):
    """Why a reply is not a delivered answer from the requested route, or None."""
    if result.get("error"):
        return f"the call failed: {result['error']}"
    if not (result.get("text") or "").strip():
        return "the call reported no error and returned no text"
    if request["route_kind"] == "plan_lane" and result.get("executor") != request["route"]:
        return f"the reply came from {result.get('executor')!r}"
    if request["route_kind"] == "metered_provider" and not result.get("served_by_metered_api"):
        return f"the reply came from {result.get('executor')!r}, not the metered API"
    return None


def _acceptance_call_evidence(result):
    return {key: result.get(key) for key in ("model", "executor", "in_tok", "out_tok", "latency", "error", "error_type",
                                            "reason", "finish_reason", "prompt_consumption", "in_tok_basis",
                                            "requested_model", "used_model", "model_replacement_reason")}


def _acceptance_outcome(problem, detail, evidence):
    return {"state": "failed" if problem else "passed", "detail": problem or detail, "evidence": evidence}


def _acceptance_reply_outcome(request, result, problem, detail, evidence, *, evaluated=True, keep_reply=False):
    """Keep selected replies in the private run record, never in the returned row or tag."""
    if result.get("model_replacement_reason"):
        detail = f"{detail}; {result['model_replacement_reason']}"
        if problem:
            problem = f"{problem}; {result['model_replacement_reason']}"
    if problem or not evaluated or keep_reply:
        reply = result.get("text") or ""
        if reply and request.get("record_directory"):
            from pathlib import Path
            directory = Path(request["record_directory"])
            directory.mkdir(mode=ACCEPTANCE_PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
            path = directory / (hashlib.sha256(request["id"].encode()).hexdigest() + ACCEPTANCE_PRIVATE_REPLY_SUFFIX)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, ACCEPTANCE_PRIVATE_FILE_MODE)
            with os.fdopen(descriptor, "w", encoding="utf-8") as private_reply:
                private_reply.write(reply)
            evidence = {**evidence, "reply_path": str(path),
                        "reply_sha256": hashlib.sha256(reply.encode("utf-8")).hexdigest()}
    if not evaluated:
        return {**_acceptance_not_evaluated(detail), "evidence": evidence}
    return _acceptance_outcome(problem, detail, evidence)


def check_route_answers(request):
    """The route returns the exact sum of two random four-digit numbers."""
    import random
    import re
    first = random.SystemRandom().randint(ACCEPTANCE_FOUR_DIGIT_MINIMUM, ACCEPTANCE_FOUR_DIGIT_MAXIMUM)
    second = random.SystemRandom().randint(ACCEPTANCE_FOUR_DIGIT_MINIMUM, ACCEPTANCE_FOUR_DIGIT_MAXIMUM)
    result, unavailable = _call_acceptance_route(request, acceptance_answer_prompt(first, second))
    if unavailable:
        return _acceptance_not_evaluated(unavailable)
    problem = _acceptance_route_problem(request, result)
    if not problem:
        # Parse only the fixed written-number format. All numeric tokens must name this one sum.
        tokens = re.findall(r"(?<!\d)\d[\d,]*(?!\d)", result["text"])
        valid = [token for token in tokens if re.fullmatch(r"\d+|\d{1,3}(?:,\d{3})+", token)]
        if len(tokens) != 1 or len(valid) != 1 or int(valid[0].replace(",", "")) != first + second:
            problem = "the reply does not hold exactly the requested sum"
    return _acceptance_reply_outcome(request, result, problem, "answered", _acceptance_call_evidence(result))


def _long_acceptance_prompt(characters, marker):
    """The question first and the marker last, so an answer proves that the end of the prompt arrived."""
    question = "The last line of this message holds one marker. Reply with that marker and nothing else.\n"
    lines, length, number = [], len(question) + len(marker), 0
    while length < characters:
        number += 1
        lines.append(f"Line {number}: entry {hashlib.sha256(str(number).encode()).hexdigest()} was filed.\n")
        length += len(lines[-1])
    return question + "".join(lines) + marker


def _refused_before_the_call(request, prompt, result):
    """Whether spendguard refused the prompt for its size before any vendor saw it, by typed reason or by its own limit."""
    carrying_limit = request["uses"]["refusal_reason"]
    if carrying_limit is not None and result.get("reason") == carrying_limit:
        return True
    fits, _ = request["uses"]["prompt_fits_route_input"](result.get("model"), prompt, None)
    return bool(result.get("error")) and not fits


ACCEPTANCE_END_MARKER_ENTROPY_BITS = 40


def check_long_prompt_arrives_whole(request):
    """A long prompt is answered from its last line, or refused before the call; never answered without its end."""
    import math
    import secrets
    # Reuse the declared common-word alphabet; independent draws supply at least the required entropy.
    word_count = math.ceil(ACCEPTANCE_END_MARKER_ENTROPY_BITS / math.log2(len(ACCEPTANCE_NUMBER_UNITS)))
    marker = " ".join(secrets.choice(ACCEPTANCE_NUMBER_UNITS) for _ in range(word_count))
    prompt = _long_acceptance_prompt(request["arguments"]["prompt_characters"], marker)
    result, unavailable = _call_acceptance_route(request, prompt)
    if unavailable:
        return _acceptance_not_evaluated(unavailable)
    evidence = {"prompt_characters": len(prompt), **_acceptance_call_evidence(result)}
    if not result.get("text") and _refused_before_the_call(request, prompt, result):
        return _acceptance_outcome(None, f"refused before the call: {result['error']}", evidence)
    problem = _acceptance_route_problem(request, result)
    if not problem and " ".join(result["text"].casefold().split()) != marker:
        problem = "answered without the marker on the prompt's last line"
    if not problem and result.get("prompt_consumption") == request["uses"]["not_consumed_whole"]:
        problem = "the vendor's token count says the prompt was not consumed whole"
    return _acceptance_reply_outcome(request, result, problem, "the end of the prompt came back", evidence)


def check_long_call_is_delivered(request):
    """Measure a whole numbered reply, then at most one ceiling-bounded longer reply."""
    import math
    import random
    import re
    from ...store.reference_data import model_catalog

    arguments = request["arguments"]
    minimum = arguments["minimum_seconds"]
    margin = arguments.get("duration_margin_factor", ACCEPTANCE_DEFAULT_DURATION_MARGIN)
    headroom = arguments["output_headroom_share"]
    start = random.SystemRandom().randint(ACCEPTANCE_FOUR_DIGIT_MINIMUM, ACCEPTANCE_FOUR_DIGIT_MAXIMUM)
    prior_rate = arguments.get("measured_lines_per_second")
    prior_tokens_per_line = arguments.get("measured_tokens_per_line")
    prior_model = arguments.get("measured_model")
    first_lines = arguments.get("first_line_count", arguments.get("paragraphs"))
    if prior_rate and prior_tokens_per_line and prior_model:
        prior_ceiling = model_catalog.published_ceiling(prior_model.split(":", 1)[-1])
        if prior_ceiling:
            requested = math.ceil(minimum * prior_rate * margin)
            prior_ceiling_lines = math.floor(prior_ceiling * (1 - headroom) / prior_tokens_per_line)
            if prior_ceiling_lines < 1:
                return _acceptance_not_evaluated("published ceiling cannot fit one numbered line at the measured token rate")
            first_lines = min(requested, prior_ceiling_lines)

    # Parse only the declared numbered-line format. Prose is not judged, and a line that does not start with a
    # four- or five-digit number (an opening sentence, a heading, a blank) is not part of the counted delivery.
    line_pattern = re.compile(r"^[\s#>*_-]*(\d{4,})\b[\s.):*_\u2013\u2014-]*(.*?)\s*$")

    def measured_call(lines):
        prompt = ACCEPTANCE_LONG_CALL_WORDING.format(lines=lines, start=start, end=start + lines - 1)
        begun = time.monotonic()
        reply, unavailable = _call_acceptance_route(request, prompt)
        elapsed = time.monotonic() - begun
        if unavailable:
            return None, unavailable, None, None
        observed = []
        for line in (reply.get("text") or "").splitlines():
            match = line_pattern.fullmatch(line)
            if match is not None:
                observed.append(match.group(1) if match.group(2) else None)
        problem = _acceptance_route_problem(request, reply)
        if not problem and (reply.get("finish_reason") or "").lower() in ACCEPTANCE_TRUNCATED_FINISH_REASONS:
            problem = "the route reported a cut-off reply"
        if not problem and observed != [str(number) for number in range(start, start + lines)]:
            problem = f"delivered {len(observed)} of {lines} numbered lines in sequence"
        call = {"elapsed_s": elapsed, "reply_characters": len(reply.get("text") or ""),
                "lines_requested": lines, "lines_delivered": len(observed), "start_number": start,
                **_acceptance_call_evidence(reply)}
        return reply, None, call, problem

    first, unavailable, first_call, problem = measured_call(first_lines)
    if unavailable:
        return _acceptance_not_evaluated(unavailable)
    first_tokens = first.get("out_tok")
    tokens_per_line = first_tokens / first_lines if isinstance(first_tokens, (int, float)) and first_tokens > 0 else None
    answered_model = first.get("model") or first.get("used_model")
    ceiling = model_catalog.published_ceiling(answered_model.split(":", 1)[-1]) if answered_model else None
    evidence = {**first_call, "calls": [first_call], "duration_margin_factor": margin,
                "output_headroom_share": headroom, "measured_lines_per_second": prior_rate,
                "published_output_ceiling": ceiling, "measured_tokens_per_line": tokens_per_line,
                "long_call_wording_identity": acceptance_long_call_wording_identity(),
                "duration_estimate_s": minimum, "deadline_grace_s": arguments["deadline_grace_seconds"],
                "overrun_s": max(0.0, first_call["elapsed_s"] - minimum - arguments["deadline_grace_seconds"])}
    if problem or first_call["elapsed_s"] > minimum:
        evidence["decision_rule"] = "first_incomplete" if problem else "first_whole_over_minimum"
        return _acceptance_reply_outcome(request, first, problem,
                                         f"delivered after {first_call['elapsed_s']:.0f} s", evidence)

    target_lines = math.ceil(minimum * first_lines / first_call["elapsed_s"] * margin) if first_call["elapsed_s"] > 0 else None
    ceiling_lines = math.floor(ceiling * (1 - headroom) / tokens_per_line) if ceiling and tokens_per_line else None
    second_lines = min(target_lines, ceiling_lines) if target_lines and ceiling_lines is not None else target_lines
    evidence.update(ceiling_bound_lines=ceiling_lines, target_lines=target_lines)
    first_saved = _acceptance_reply_outcome({**request, "id": request["id"] + "/first"}, first, None,
                                            "first whole reply", first_call, keep_reply=True)
    evidence["calls"][0] = first_saved["evidence"]
    if not second_lines or second_lines < 1:
        evidence["decision_rule"] = "second_size_unknown"
        return _acceptance_reply_outcome(request, first, None, "could not size a second call", evidence, evaluated=False)
    second, unavailable, second_call, problem = measured_call(second_lines)
    if unavailable:
        evidence["decision_rule"] = "second_unavailable"
        return {**_acceptance_not_evaluated(unavailable), "evidence": evidence}
    evidence["calls"].append(second_call)
    evidence.update(elapsed_s=second_call["elapsed_s"], lines_requested=second_lines,
                    lines_delivered=second_call["lines_delivered"], out_tok=second.get("out_tok"),
                    overrun_s=max(0.0, second_call["elapsed_s"] - minimum - arguments["deadline_grace_seconds"]))
    ceiling_bound = ceiling_lines is not None and second_lines == ceiling_lines and ceiling_lines < target_lines
    if problem:
        evidence["decision_rule"] = "second_incomplete"
    elif second_call["elapsed_s"] > minimum:
        evidence["decision_rule"] = "second_whole_over_minimum"
    elif ceiling_bound and ceiling and tokens_per_line:
        evidence["decision_rule"] = "ceiling_bound_whole"
    else:
        evidence["decision_rule"] = "second_whole_too_short"
    passed_at_ceiling = evidence["decision_rule"] == "ceiling_bound_whole"
    detail = (f"the longest reply this model may write was delivered whole in {second_call['elapsed_s']:.1f} s, "
              "so no single reply of this model reaches the minimum" if passed_at_ceiling else
              f"delivered after {second_call['elapsed_s']:.0f} s" if second_call["elapsed_s"] > minimum else
              f"call lasted {second_call['elapsed_s']:.1f} s, below promised {minimum} s")
    returned = _acceptance_reply_outcome({**request, "id": request["id"] + "/second"}, second, problem,
                                         detail, evidence, evaluated=bool(problem or second_call["elapsed_s"] > minimum
                                                                         or passed_at_ceiling), keep_reply=True)
    if "reply_path" in returned["evidence"]:
        evidence["calls"][-1] = {**second_call, "reply_path": returned["evidence"]["reply_path"],
                                  "reply_sha256": returned["evidence"]["reply_sha256"]}
    return returned


def _acceptance_scratch_repository(folder):
    """A repository with one committed file, and a git runner bound to it."""
    import pathlib
    import subprocess
    repository = pathlib.Path(folder) / "repository"
    repository.mkdir()

    def scratch_git(*arguments, **options):
        return subprocess.run(["git", "-C", str(repository), "-c", "user.name=acceptance", "-c", "user.email=acceptance@invalid",
                               "-c", "commit.gpgsign=false", *arguments], capture_output=True, text=True, check=True, **options).stdout
    (repository / _ACCEPTANCE_SCRATCH_FILE).write_text("first line\n", encoding="utf-8")
    scratch_git("init", "--quiet")
    scratch_git("add", _ACCEPTANCE_SCRATCH_FILE)
    scratch_git("commit", "--quiet", "-m", "start")
    return repository, scratch_git


def _agent_patch_problem(repository, scratch_git, patch, marker):
    """Apply the delivered patch and check both halves of the task: the edit, and the command's own output."""
    import subprocess
    if not patch.strip():
        return "the job ended done with an empty patch"
    try:
        scratch_git("apply", "-", input=patch)
    except subprocess.CalledProcessError as error:
        return f"the delivered patch does not apply: {error.stderr.strip()}"
    if marker not in (repository / _ACCEPTANCE_SCRATCH_FILE).read_text(encoding="utf-8"):
        return "the patch does not hold the requested edit"
    proof = repository / _ACCEPTANCE_PROOF_FILE
    if not proof.is_file() or proof.read_text(encoding="utf-8").strip() != scratch_git("hash-object", _ACCEPTANCE_SCRATCH_FILE).strip():
        return "the patch does not hold the output of the requested command"
    return None


def check_agent_edits_and_runs(request):
    """The lane's agent edits a file and runs a command, and its job ends done with a patch that holds both."""
    start_delegate_job = request["uses"]["start_delegate_job"]
    wait_for_delegate_job = request["uses"]["wait_for_delegate_job"]
    marker, timeout_s = _acceptance_marker(), request["arguments"]["timeout_s"]
    repository, scratch_git = _acceptance_scratch_repository(request["workdir"])
    task = (f"In this repository, append a line holding exactly {marker} to {_ACCEPTANCE_SCRATCH_FILE}. Then run the shell command "
            f"`git hash-object {_ACCEPTANCE_SCRATCH_FILE} > {_ACCEPTANCE_PROOF_FILE}` and leave both files in place. Do not commit.")
    started = start_delegate_job(task, intent=ACCEPTANCE_INTENT, provider=request["route"],
                                 cwd=str(repository), timeout=timeout_s)
    if not started.get("job_id"):
        return {**_acceptance_not_evaluated(f"no agent job was started: {started.get('why') or started.get('status')}"),
                "evidence": started}
    finished = wait_for_delegate_job(started["job_id"], timeout=timeout_s)
    execution = finished.get("execution") or {}
    patch = (execution.get("worktree") or {}).get("patch") or ""
    evidence = {"job_id": started["job_id"], "state": finished.get("state"), "terminal_reason": finished.get("terminal_reason"),
                "patch": patch}
    problem = (_agent_patch_problem(repository, scratch_git, patch, marker) if finished.get("state") == "done" else
               f"the job ended {finished.get('state')}: {finished.get('terminal_reason') or finished.get('error')}")
    return _acceptance_outcome(problem, "the patch holds the edit and the command's output", evidence)


def _cut_off_metered_reply(provider, model, request):
    """Break the response transport after the first chunk and read until that break reaches the gate."""
    openai_compatible_client = request["uses"]["openai_compatible_client"]
    output_token_limit_parameter = request["uses"]["output_token_limit_parameter"]
    from spendguard.manage.admission.billed_ceiling_scope import acceptance_single_send_scope
    prompt = acceptance_cutoff_prompts(request["arguments"]["paragraphs"])[0]
    with acceptance_single_send_scope():
        client = openai_compatible_client(provider, request["arguments"]["timeout_s"])
        stream = client.chat.completions.create(
            model=model, messages=[{"role": "user", "content": prompt}], stream=True,
            **{output_token_limit_parameter(model): request["arguments"]["output_tokens"]})
        chunks = iter(stream)
        next(chunks)
        response = getattr(stream, "response", None)
        if response is None:
            chunks.close()
            stream.close()
            return False
        response.close()
        try:
            for _chunk in chunks:
                pass
        except Exception:
            return True
        finally:
            stream.close()
        return False


def check_cut_off_call_is_contained(request):
    """A cut-off metered reply never blocks another paid call while it remains unfinished."""
    list_unfinished, close_unfinished = request["uses"]["list_unfinished_calls"], request["uses"]["settle_unfinished_call"]
    target = acceptance_metered_target()
    if target is None:
        return _acceptance_not_evaluated("no keyed OpenAI-compatible provider has a priced model")
    provider, model = target
    known = {row["id"] for row in list_unfinished()}
    connection_broke = _cut_off_metered_reply(provider, model, request)
    left = [row for row in list_unfinished()
            if row["id"] not in known and (row["provider"], row["model"]) == (provider, model)]
    if not connection_broke:
        return _acceptance_not_evaluated("the stream did not report a broken connection under its reader")
    first, second_evidence = _try_metered_call(provider, model, request)
    settled = [close_unfinished(row["id"], row["provider"], row["model"], "cut off by the release acceptance run",
                                actor=ACCEPTANCE_INTENT, apply=True) for row in left]
    evidence = {"target": f"{provider}:{model}", "unfinished_calls_left": [row["id"] for row in left],
                "refused_while_unfinished": first, "closed": settled, "paid_calls": [None, second_evidence]}
    if not left:
        return {**_acceptance_not_evaluated("the cut-off call was not recorded as unfinished"), "evidence": evidence}
    return _acceptance_outcome(f"paid calls were refused while another call was unfinished: {first}" if first else None,
                               "other paid calls were admitted while the cut-off call was unfinished", evidence)


def _try_metered_call(provider, model, request):
    """Return a tiny paid call's refusal, if any, and its measured usage evidence."""
    try:
        from spendguard.manage.admission.billed_ceiling_scope import acceptance_single_send_scope
        with acceptance_single_send_scope():
            result = _execution_accessors.resolve_call(
                f"{provider}:{model}", acceptance_cutoff_followup_prompt(), sig=ACCEPTANCE_INTENT,
                timeout_s=request["arguments"]["timeout_s"], metered_only=True,
                retries=ACCEPTANCE_SINGLE_SEND_RETRIES, no_substitution=True, base_fallback=False,
                _conn_tries=ACCEPTANCE_SINGLE_SEND_RETRIES, _coalesce_eligible=False)
    except Exception as refusal:
        return f"{type(refusal).__name__}: {refusal}", None
    problem = result.get("error") or (None if (result.get("text") or "").strip() else "the second call returned no answer")
    return problem, _acceptance_call_evidence(result)
