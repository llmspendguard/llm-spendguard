"""Subscription-lane ACTIVATION surface — tell any user exactly what stands between them and their plans.

The pool ships inert until each lane's CLI exists AND is logged in, and both failures are SILENT by design
at call time (degrade to API, never break). That silence is wrong at SETUP time: `spendguard init` and
`spendguard doctor` print this status whenever advisor.executor covers a lane, and `spendguard lanes --probe`
verifies end-to-end with one tiny plan-billed prompt per lane (the definitive check — $0 on the billed axis).

Auth detection is artifact-based and HONEST about its limits (learned live 2026-07-16): the macOS keychain
item can belong to the DESKTOP app while the CLI is logged out, so keychain-only reads as 'unknown', never
'ok' — only each CLI's own credentials file (or a live probe) proves the lane.
"""


from ..capability_cli_parsing import registered_cli_option_token
from ..manage.admission import admission_accessors as _lane_refusal_accessors
import math
import contextvars
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .. import config, lane_registry   # config: probe cache via update_json; lane_registry: the ONE lane data table
from spendguard.store.reference_data import reference_data_accessors

# Per-lane auth artifacts, keychain services, probe tiers and login steps ALL live in lane_registry now (one place).
# A test isolates a lane's artifacts by repointing its row's `creds` (lane_registry.lane_spec(x)["creds"] = (tmp,)).
_PROBE_PROMPT = "Reply with exactly: OK"
# Probe with an EXPLICIT cheap tier: a probe with no --model runs on the CLI's default-model setting, which
# can be stale (live 2026-07-16: a 404 on an old sonnet snapshot) — real lane calls always pass the advisor's
# tier, so the probe must too or it reports a failure the lane would never hit.
_PROBE_TIER = lane_registry.probe_tiers()   # {lane: probe tier} — derived from the ONE registry (None = lane default)
_QUOTA_WARN_PCT = 25          # DISPLAY-ONLY: the headroom bar flags yellow below this. NOT a routing threshold (that is
#                               config-driven + evidence-based, Phase 2) — this only colours a human-facing gauge.
_PARTIAL_RESULTS_SUFFIX = ".partial-results"


def _lane_fan_row_completed(result):
    return bool(result.get('text') and not (result.get('fan_refused') or result.get('refusal_class') or result.get('error')))


def _write_lane_fan_results_atomically(out_path, tasks, results, *, completed_only=False):
    import json
    target = Path(out_path)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, delete=False,
                                         prefix=target.name + _PARTIAL_RESULTS_SUFFIX + "." if completed_only else None) as output:
            temporary_path = output.name
            for index, result in enumerate(results):
                if completed_only and not _lane_fan_row_completed(result):
                    continue
                output.write(json.dumps({"i": index, "task": tasks[index], **result}) + "\n")
        if completed_only:
            partial_path, temporary_path = temporary_path, None
            return partial_path
        os.replace(temporary_path, target)
    finally:
        if temporary_path is not None and os.path.exists(temporary_path):
            os.unlink(temporary_path)


def _probe_cache_path():
    from .. import config
    return config.HOME / "lanes_probe.json"


def _last_probe_ok(lane, *, strict=False):
    """(True, ISO timestamp) if the last recorded probe of this lane succeeded — the definitive auth evidence on
    macOS, where the claude CLI stores login in the keychain and no credentials file ever appears."""
    import json
    try:
        r = json.loads(_probe_cache_path().read_text()).get(lane) or {}
        return (r.get("ok") if strict else bool(r.get("ok")), r.get("ts") or "")
    except FileNotFoundError:
        return (None if strict else False, "")
    except Exception:
        if strict:
            raise
        return (False, "")


def _record_probe(lane, ok):
    import datetime
    p = _probe_cache_path()
    # THROUGH THE ONE WRITER. `except: d = {}` then a full rewrite meant an unreadable probe file
    # silently discarded every OTHER lane's recorded state, and the non-atomic write could truncate it.
    config.update_json(p, lambda d: d.update({lane: {
        "ok": bool(ok),
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}}),
        reason="lane-probe")


def _import_executor_module(spec):
    """The `<name>_exec` module that drives a lane, imported lazily by its registry `exec` name (never at load)."""
    import importlib
    return importlib.import_module(".." + spec["exec"], __package__)


def _lane_auth(spec):
    """Readiness of ONE lane, DATA-DRIVEN from its lane_registry row — the single auth path every lane shares,
    replacing the five per-lane auth fns that drifted:
      • KEY lane → 'ok' iff its plan key resolves (the exec's available()), else 'missing';
      • CLI lane → 'ok' iff a live probe succeeded (definitive) OR any login artifact in the row exists; else a bare
                   macOS keychain item (ONLY if the row names one) is INCONCLUSIVE → 'unknown' (it may be the desktop
                   app's, not the CLI's login — the honesty rule from 2026-07-16); else 'missing'.
    A new lane needs no auth code — just its row (kind + creds + optional keychain)."""
    if spec["kind"] == "key":
        return "ok" if _import_executor_module(spec).available() else "missing"
    ok, _ = _last_probe_ok(spec["lane"])
    if ok:
        return "ok"                       # a successful live probe is the definitive evidence
    if any(c.exists() for c in (spec.get("creds") or ())):
        return "ok"                       # the CLI's own login artifact proves the lane
    ks = spec.get("keychain")
    if ks and sys.platform == "darwin":
        try:
            r = subprocess.run(["security", "find-generic-password", "-s", ks], capture_output=True, timeout=5)
            if r.returncode == 0:
                return "unknown"          # an item exists but may be the desktop app's, not the CLI's login
        except Exception:
            pass
    return "missing"


# Positive AUTH check cache — a lane's OWN status command is authoritative but a subprocess, so cache it briefly: a
# logged-out lane fails many calls in a burst, so the first pays ~one status call and the rest read this within the
# TTL. Short TTL so a re-login is picked up promptly (the lane goes green within a minute of `claude auth login`).
# BOUNDED BY CONSTRUCTION: only a KNOWN registry lane is ever cached (an unknown name returns without writing), so the
# dict can hold at most one entry per lane_registry row (a fixed handful), never grows with arbitrary input.
_AUTH_STATUS_TTL_S = 60.0
_auth_status_cache = {}   # {lane: (monotonic_ts, {"authed": bool|None, "cmd": str})}


def lane_auth_status(lane, ttl=_AUTH_STATUS_TTL_S, use_cache=True):
    """POSITIVE login state for a lane → {"authed": True|False|None, "cmd": <relogin_cmd>}. Asks the lane's exec its
    OWN auth_status() — claude/codex read a STRUCTURAL loggedIn bool / exit code, never error prose. A lane WITHOUT a
    cheap status command (gemini/zai/kimi have none) returns None (inconclusive), so this NEVER falsely claims a
    logout; those lanes still surface a real failure through the ordinary error path. `cmd` is the registry's authored
    relogin_cmd (one place). Cached briefly so a burst of failures shares one status call. Never raises — call path."""
    causes = []
    try:
        spec = lane_registry.lane_spec(lane)
        if not spec:
            return {"authed": None, "cmd": ""}            # unknown lane: never cached, so the cache stays registry-bounded
        now = time.monotonic()
        hit = _auth_status_cache.get(lane)
        if use_cache and hit and (now - hit[0]) < ttl:
            return hit[1]
        authed = None
        try:
            fn = getattr(_import_executor_module(spec), "auth_status", None)
            if fn:
                r = fn()
                a = r.get("authed") if isinstance(r, dict) else None
                authed = a if isinstance(a, bool) else None
        except Exception as error:
            authed = None
            causes.append(dict(kind="unreviewed", source="lane_auth_status",
                               reason=f"lane auth status failed: {type(error).__name__}: {error}",
                               exception_type=type(error).__name__, exception_message=str(error)))
        if authed is True:                                # a positive auth RETRACTS a stale 'logged out' banner, so a
            try:                                          # re-login (or any positive re-check) self-heals it on the
                from .. import reliability                 # spot — not only a subsequent SERVED call. No-op when clean.
                reliability.note_lane_ok(lane, auth_only=True)
            except Exception as error:
                causes.append(dict(kind="unreviewed", source="lane_auth_health_write",
                                   reason=f"lane auth health update failed: {type(error).__name__}: {error}",
                                   exception_type=type(error).__name__, exception_message=str(error)))
        out = {"authed": authed, "cmd": str(spec.get("relogin_cmd") or "")}
        if causes:
            out["causes"] = causes
        _auth_status_cache[lane] = (now, out)             # only KNOWN lanes reach here → bounded to the registry size
        return out
    except Exception as error:
        causes.append(dict(kind="unreviewed", source="lane_auth_status",
                           reason=f"lane auth status failed: {type(error).__name__}: {error}",
                           exception_type=type(error).__name__, exception_message=str(error)))
        return {"authed": None, "cmd": "", "causes": causes}


def _lane_cli_presence(spec):
    mod = _import_executor_module(spec)
    has_bin = hasattr(mod, "_bin")
    return has_bin, mod._bin() if has_bin else None


def lanes_status():
    """One dict per lane: is it enabled by advisor.executor, is its CLI on this host, does a login artifact exist,
    and the exact activation step if not. DATA-DRIVEN — one row per lane in lane_registry, NO per-lane code here
    (add a lane's row and it appears). Free — no network, no model calls. No static login URL exists to print: each
    CLI generates a ONE-TIME OAuth link when you start its login; the row's `login` is the link-generator step."""
    from spendguard.generate.execution.execution_accessors import resolve__executor
    ex = resolve__executor()
    out = []
    for lane in lane_registry.all_lanes():
        try:
            out.append(_collect_lane_status_row(lane, ex))
        except _lane_refusal_accessors.resolve_deliberate_stop_types():
            raise
        except Exception as error:
            reason = f"lane status failed: {type(error).__name__}: {error}"
            out.append(dict(lane=lane, provider=None, enabled=ex in ("pool", lane), cli=None,
                            auth=f"error:{reason}", activate=None, error=reason,
                            causes=[dict(kind="unreviewed", source="lane_status", reason=reason,
                                         exception_type=type(error).__name__, exception_message=str(error))]))
    return {"executor": ex, "lanes": out}


def _collect_lane_status_row(lane, ex):
    spec = lane_registry.lane_spec(lane)
    # A lane is CLI-based (its exec exposes _bin → a host binary to find + a login artifact) or KEY-based (an
    # HTTP endpoint + key, no binary). The module DECLARES which by whether it defines _bin; readiness for both
    # is _lane_auth (login artifact / probe for CLI lanes, key presence for key lanes).
    has_bin, cli = False, None
    try:
        has_bin, cli = _lane_cli_presence(spec)
        # CLI lane: auth is only meaningful once the binary exists (no CLI ⇒ nothing to be logged into).
        # Key lane: auth IS the key check, so always run it.
        auth = _lane_auth(spec) if (cli or not has_bin) else "missing"
    except _lane_refusal_accessors.resolve_deliberate_stop_types():
        raise
    except Exception as e:
        # One lane's auth probe (a login-artifact read / keychain lookup) must not abort the status of the
        # OTHER lanes. Report this lane's auth as an error and keep going — the activation step still shows.
        auth = f"error:{type(e).__name__}: {e}"
        auth_cause = {"kind": "unreviewed", "source": "lane_auth", "reason": auth,
                      "exception_type": type(e).__name__, "exception_message": str(e)}
    else:
        auth_cause = None
    steps = []
    if has_bin and not cli:
        steps.append(f"install the {lane} CLI (then `spendguard lanes` to re-check)")
    if auth != "ok":
        steps.append(spec["login"])
    concurrency_evidence = ({"description": "no limit seen"} if
                            "concurrency_evidence_for" not in _lane_refusal_accessors._admission_resolvers else
                            _lane_refusal_accessors.resolve_concurrency_evidence_for(f"lane:{lane}"))
    row = dict(lane=lane, provider=spec["provider"], enabled=ex in ("pool", lane), cli=cli, auth=auth,
               activate=("; ".join(steps) or None),
               concurrency_evidence=concurrency_evidence)
    if auth_cause:
        row.update(error=auth, causes=[auth_cause])
    return row


def _lane_mods():
    """lane name → its executor module, DERIVED from the ONE lane registry (add a lane's row and it appears here).
    The single source for 'which module runs and reports this lane', shared by probe() (run_prompt) and
    lane_headroom() (usage())."""
    modules = {}
    for ln in lane_registry.all_lanes():
        try:
            modules[ln] = _import_executor_module(lane_registry.lane_spec(ln))
        except _lane_refusal_accessors.resolve_deliberate_stop_types():
            raise
        except Exception as error:
            modules[ln] = error
    return modules


# Reserve capacity for the existing system load; a CLI can consume roughly one core
# during cold start. Operators may override both the concurrency and lane budgets.
_LANE_MIN_WORKERS = 1
_LANE_DEFAULT_TIMEOUT_S = 20.0
_LANE_COLD_TIMEOUTS_S = {"gemini": 30.0}


def lane_timeout_entry_error(lane, value):
    """Return a reason an override is invalid, or None for a usable timeout."""
    if lane not in lane_registry.all_lanes():
        return f"unknown lane {lane!r}"
    try:
        valid = not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value > 0
    except OverflowError:
        valid = False
    return None if valid else f"{lane!r}: {value!r} must be a finite number greater than zero"


def validate_lane_timeout_mapping(value, *, allow_removal=False):
    if not isinstance(value, dict):
        raise ValueError(f"lane timeouts must be a JSON object, got {value!r}")
    for lane, timeout in value.items():
        if allow_removal and timeout is None and lane in lane_registry.all_lanes():
            continue
        error = lane_timeout_entry_error(lane, timeout)
        if error:
            raise ValueError(error)


def _lane_probe_scheduling_facts():
    configured = config._cfg_get("reliability", "lane_probe_workers", None)
    if configured is not None:
        return {"workers": max(_LANE_MIN_WORKERS, int(configured)), "configured_workers": configured,
                "cpu_count": None, "load_average": None, "minimum_workers": _LANE_MIN_WORKERS}
    cpu_count = os.cpu_count() or _LANE_MIN_WORKERS
    try:
        load_average = os.getloadavg()[0]
        available = cpu_count - load_average
    except (AttributeError, OSError):
        load_average = None
        available = _LANE_MIN_WORKERS
    return {"workers": max(_LANE_MIN_WORKERS, math.floor(available)), "configured_workers": None,
            "cpu_count": cpu_count, "load_average": load_average, "minimum_workers": _LANE_MIN_WORKERS}


_LANE_PROBE_REASON_SINK = contextvars.ContextVar("lane_probe_reason_sink", default=None)


def _record_lane_probe_observation(callback, cause):
    if callback:
        record_cause = getattr(callback, "record_health_cause", None)
        if record_cause:
            record_cause(cause["kind"], cause["source"], cause["reason"])
        else:
            callback(cause["reason"])


def probe_eval_judge_readiness(lane, *, deadline=None):
    """Refresh one judge lane using the same bounded probe cache as lane status."""
    own_deadline = time.monotonic() + _LANE_DEFAULT_TIMEOUT_S
    deadline = min(deadline, own_deadline) if deadline is not None else own_deadline
    if time.monotonic() >= deadline:
        return {"ok": False, "error": "overall deadline exceeded"}
    module = _import_executor_module(lane_registry.lane_spec(lane))
    result = _scheduled_lane_probe(lane, module, None, deadline)
    _record_probe(lane, result.get("ok"))
    return result


def _scheduled_lane_probe(name, mod, timeout_s, deadline, record_reason=None):
    configured = config._cfg_get("reliability", "lane_timeouts_s", {})
    budget = _LANE_COLD_TIMEOUTS_S.get(name, timeout_s or _LANE_DEFAULT_TIMEOUT_S)
    warning = None
    if not isinstance(configured, dict):
        warning = f"configured lane timeouts ignored: expected an object, got {configured!r}"
    elif name in configured:
        reason = lane_timeout_entry_error(name, configured[name])
        if reason:
            warning = f"configured timeout ignored: {reason}"
        else:
            budget = float(configured[name])
    if warning and record_reason:
        record_reason(warning)
    remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
    clipped = remaining is not None and remaining < budget
    if remaining is not None and remaining <= 0:
        if record_reason:
            record_reason("overall deadline exceeded")
        causes = [dict(kind="unreviewed", source="lane_deadline", reason="overall deadline exceeded",
                       exception_type=None, exception_message=None)]
        if warning:
            causes.append(dict(kind="warning", source="lane_configuration", reason=warning))
        return dict(lane=name, ok=False, error="overall deadline exceeded", latency_s=0.0,
                    timed_out=True, timeout_clipped=True, configuration_warning=warning,
                    causes=causes)
    observed = []

    def record_observed_lane_reason(reason, kind):
        if reason not in observed:
            observed.append(reason)
            _record_lane_probe_observation(record_reason, dict(kind=kind, source=f"lanes:{name}", reason=reason))

    token = _LANE_PROBE_REASON_SINK.set(record_observed_lane_reason)
    try:
        row = _run_lane_probe(name, mod, min(budget, remaining) if clipped else budget)
    finally:
        _LANE_PROBE_REASON_SINK.reset(token)
    if record_reason and row.get("error") and row["error"] not in observed:
        record_reason(row["error"])
    row["timeout_clipped"] = clipped
    if row.get("timed_out") and clipped and time.monotonic() >= deadline:
        row["error"] = "overall deadline exceeded"
        row.setdefault("causes", []).append(dict(kind="unreviewed", source="lane_deadline",
                                                  reason=row["error"], exception_type=None,
                                                  exception_message=None))
        if record_reason:
            record_reason(row["error"])
    if warning:
        row["configuration_warning"] = warning
        row.setdefault("causes", []).append(dict(kind="warning", source="lane_configuration", reason=warning))
    return row


def _run_lane_probe(ln, mod, timeout_s):
    import spendguard.manage.admission.admission_accessors as _gate
    started = time.monotonic()
    kw = {"model": _PROBE_TIER.get(ln)}
    if timeout_s is not None:
        kw["timeout"] = timeout_s
    probe_cause = None
    try:
        import spendguard.manage.token_operations as lane_dispatch
        budget = timeout_s if timeout_s is not None else _LANE_DEFAULT_TIMEOUT_S
        lane_dispatch.resolve_acquire_explicit_lane(ln, budget)
        try:
            remaining = budget - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError("lane probe admission exhausted its deadline")
            kw["timeout"] = remaining
            r = mod.run_prompt(_PROBE_PROMPT, **kw)
        finally:
            lane_dispatch.resolve_release_explicit_lane(ln)
    except _gate.resolve_deliberate_stop_types():
        raise
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        observer = _LANE_PROBE_REASON_SINK.get()
        if observer:
            observer(error, "unreviewed" if isinstance(e, (TimeoutError, subprocess.TimeoutExpired)) else "failure")
        r = {"error": error,
             "timed_out": isinstance(e, (TimeoutError, subprocess.TimeoutExpired))}
        probe_cause = dict(kind="unreviewed" if r["timed_out"] else "failure", source="lane_probe",
                           reason=error, exception_type=type(e).__name__, exception_message=str(e))
    error = r.get("error")
    observer = _LANE_PROBE_REASON_SINK.get()
    if observer and error:
        observer(error, "unreviewed" if r.get("timed_out") else "failure")
    elapsed = time.monotonic() - started
    if not error and not r.get("timed_out") and not (r.get("text") or "").strip():
        error = "empty probe response"
        if observer:
            observer(error, "failure")
    ok = not error and not r.get("timed_out")
    row = dict(lane=ln, ok=ok, error=error, text=(r.get("text") or "")[:40],
               latency=round(elapsed, 2), latency_s=elapsed, timed_out=bool(r.get("timed_out")),
               status_code=r.get("status_code"), exit_status=r.get("exit_status"))
    if probe_cause is None:
        kind = "unreviewed" if row["timed_out"] else "ok" if ok else "failure"
        probe_cause = dict(kind=kind, source="lane_probe", reason=error or ("probe succeeded" if ok else "probe timed out"),
                           exception_type=r.get("error_type"), exception_message=r.get("error"))
    row["causes"] = [probe_cause]
    return row


def probe(timeout_s=None, deadline=None, scheduling=None, include_disabled=False, record_reason=None):
    """Probe enabled lanes, or all registered lanes when requested, concurrently."""
    return _probe_lane_set(timeout_s, deadline, scheduling, include_disabled=include_disabled,
                           record_reason=record_reason)


def _probe_lane_set(timeout_s, deadline, scheduling, include_disabled, record_reason=None):
    """Probe enabled lanes concurrently, returning explicit timeout rows at the deadline."""
    from concurrent.futures import wait
    import contextvars
    from spendguard.store.configuration import new_package_exit_bounded_executor
    mods = _lane_mods()
    rows = []
    facts = _lane_probe_scheduling_facts()
    if scheduling is not None:
        scheduling.update(facts)
    pool = new_package_exit_bounded_executor(max_workers=facts["workers"])
    pending = {}
    try:
        for ln in lanes_status()["lanes"]:
            name = ln["lane"]
            if ln.get("error"):
                rows.append(dict(lane=name, ok=False, error=ln["error"], latency_s=0.0, timed_out=False))
                rows[-1]["causes"] = ln.get("causes") or [dict(kind="unreviewed", source="lane_status", reason=ln["error"])]
                for cause in rows[-1]["causes"]:
                    _record_lane_probe_observation(record_reason, cause)
            elif not ln["enabled"] and not include_disabled:
                rows.append(dict(lane=name, skipped="not enabled by advisor.executor", latency_s=0.0, timed_out=False))
            elif name not in mods:
                rows.append(dict(lane=name, ok=False, error="no probe runner for this lane", latency_s=0.0, timed_out=False))
                rows[-1]["causes"] = [dict(kind="unreviewed", source="lane_probe", reason=rows[-1]["error"])]
                _record_lane_probe_observation(record_reason, rows[-1]["causes"][0])
            elif isinstance(mods[name], Exception):
                error = mods[name]
                reason = f"lane probe failed: {type(error).__name__}: {error}"
                rows.append(dict(lane=name, ok=False, error=reason, latency_s=0.0, timed_out=False))
                rows[-1]["causes"] = [dict(kind="unreviewed", source="lane_probe", reason=reason,
                                           exception_type=type(error).__name__, exception_message=str(error))]
                _record_lane_probe_observation(record_reason, rows[-1]["causes"][0])
            else:
                started = time.monotonic()
                options = {"record_reason": record_reason} if record_reason else {}
                pending[pool.submit(contextvars.copy_context().run, _scheduled_lane_probe, name, mods[name], timeout_s, deadline, **options)] = (name, started)
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        done, unfinished = wait(pending, timeout=remaining)
        for future in done:
            try:
                row = future.result()
                if not row.get("timed_out"):
                    try:
                        _record_probe(row["lane"], row["ok"])
                    except Exception as error:
                        reason = f"lane probe cache write failed: {type(error).__name__}: {error}"
                        row.setdefault("causes", []).append(dict(kind="unreviewed", source="lane_probe_cache",
                            reason=reason, exception_type=type(error).__name__, exception_message=str(error)))
                        if record_reason:
                            record_reason(reason)
            except _lane_refusal_accessors.resolve_deliberate_stop_types():
                raise
            except Exception as error:
                name, started = pending[future]
                reason = f"lane probe failed: {type(error).__name__}: {error}"
                if record_reason:
                    record_reason(reason)
                row = dict(lane=name, ok=False, error=reason, latency_s=time.monotonic() - started,
                           timed_out=isinstance(error, (TimeoutError, subprocess.TimeoutExpired)))
                row["causes"] = [dict(kind="unreviewed" if row["timed_out"] else "failure",
                                      source="lane_probe", reason=reason, exception_type=type(error).__name__,
                                      exception_message=str(error))]
            rows.append(row)
        for future in unfinished:
            name, started = pending[future]
            elapsed = time.monotonic() - started
            rows.append(dict(lane=name, ok=False, error="overall deadline exceeded", latency=elapsed,
                             latency_s=elapsed, timed_out=True, timeout_clipped=True,
                             causes=[dict(kind="unreviewed", source="lane_deadline",
                                          reason="overall deadline exceeded", exception_type=None,
                                          exception_message=None)]))
            if record_reason:
                record_reason(rows[-1]["error"])
            future.cancel()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return rows


_HEADROOM_SNAPSHOT = "lane_headroom"      # persisted cross-process so the routing hot path reads it without a CLI call
_HEADROOM_NO_READER = "no_reader"
_HEADROOM_NO_DATA = "reader_no_data"
_HEADROOM_KNOWN = "known"
_HEADROOM_PERCENT_MINIMUM = 0
_HEADROOM_PERCENT_MAXIMUM = 100
_HEADROOM_METADATA_UNKNOWN = "unknown"
_HEADROOM_REFRESH_HOURS_DEFAULT = 0.5     # headroom moves with usage → refresh more often than the 6h balances cache
_HEADROOM_MAX_USABLE_AGE_HOURS_DEFAULT = 3.0
_HEADROOM_SECONDS_PER_HOUR = 3600
_CODEX_POOL_HEALTH_FRESH_INTERVALS = 2


def _merge_codex_pool_health_snapshot(rows):
    """Attach recent owner-published pool health without contacting the broker."""
    if not any(row.get("lane") == "codex" for row in rows):
        return rows
    health = config.load_state(config.CODEX_POOL_HEALTH_STATE_NAME, {})
    health = health if isinstance(health, dict) else {}
    stamp, interval = health.get("asof"), health.get("health_interval_s")
    degraded, size = health.get("degraded_count"), health.get("effective_size")
    valid_time = all(isinstance(value, (int, float)) and not isinstance(value, bool)
                     and math.isfinite(value) for value in (stamp, interval))
    valid_counts = all(isinstance(value, int) and not isinstance(value, bool) and value >= 0
                       for value in (degraded, size))
    fresh = (valid_time and interval > 0 and 0 <= time.time() - stamp
             <= interval * _CODEX_POOL_HEALTH_FRESH_INTERVALS)
    if not (fresh and valid_counts and degraded <= size):
        degraded, size = None, None
    return [dict(row, pool_degraded_count=degraded, pool_effective_size=size)
            if row.get("lane") == "codex" else row for row in rows]


def headroom_snapshot_read():
    """Read and validate persisted windows once, without probing providers."""
    try:
        snapshot = config.load_state(_HEADROOM_SNAPSHOT, {})
    except Exception as error:  # Only snapshot I/O degrades to unknown; reservation errors still surface.
        return {"rows": [], "headroom_read_error": f"{type(error).__name__}: {error}"}
    if not isinstance(snapshot, dict):
        return {"rows": [], "headroom_read_error": "invalid snapshot"}

    def finite_number(value):
        try:
            return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        except OverflowError:
            return False

    now = time.time()
    stamp = snapshot.get("asof")
    hours = config._cfg_get("lanes", "headroom_max_usable_age_hours", _HEADROOM_MAX_USABLE_AGE_HOURS_DEFAULT)
    if not finite_number(hours) or hours <= 0:
        hours = _HEADROOM_MAX_USABLE_AGE_HOURS_DEFAULT
    age = now - stamp if finite_number(stamp) else None
    fresh = age is not None and 0 <= age <= hours * _HEADROOM_SECONDS_PER_HOUR
    rows = snapshot.get("rows")
    if not isinstance(rows, list):
        return {**snapshot, "rows": [], "headroom_read_error": "snapshot missing or unreadable rows"}
    filtered = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        result = dict(row)
        buckets = row.get("buckets")
        windows = buckets if isinstance(buckets, list) and buckets else [row]
        usable = []
        invalid = False
        for window in windows:
            if not isinstance(window, dict):
                invalid = True
                break
            remaining, reset = window.get("remaining_pct"), window.get("reset_ts")
            if not (finite_number(remaining) and _HEADROOM_PERCENT_MINIMUM <= remaining <= _HEADROOM_PERCENT_MAXIMUM
                    and finite_number(reset)):
                invalid = True
                break
            if reset > now:
                usable.append(window)
        if fresh and row.get("known") is True and not invalid and usable:
            binding = min(usable, key=lambda window: (window["remaining_pct"], window["reset_ts"]))
            result.update(known=True, remaining_pct=binding["remaining_pct"], reset_ts=binding["reset_ts"])
            if isinstance(buckets, list) and buckets:
                result["buckets"] = usable
                if len(usable) != len(buckets):
                    result["remaining_abs"] = None
        else:
            result.update(known=False, remaining_pct=None, reset_ts=None, remaining_abs=None)
            result["headroom_gap"] = ("snapshot too old" if age is not None and age > hours * _HEADROOM_SECONDS_PER_HOUR
                                      else "unusable provider reading")
        filtered.append(result)
    return {**snapshot, "rows": filtered, "headroom_age_hours": age / _HEADROOM_SECONDS_PER_HOUR if age is not None else None}


def headroom_refresh_hours():
    """Return the configured snapshot refresh interval used by the owner and readers."""
    try:
        return float(os.environ.get("SPENDGUARD_HEADROOM_REFRESH_HOURS")
                     or config._cfg_get("lanes", "headroom_refresh_hours", _HEADROOM_REFRESH_HOURS_DEFAULT))
    except Exception:
        return float(_HEADROOM_REFRESH_HOURS_DEFAULT)


def refresh_headroom_if_stale():
    """Re-fetch + PERSIST the lane headroom snapshot when it is older than lanes.headroom_refresh_hours (default
    0.5h; 0 disables), on the `saas sync` cadence — the same no-dedicated-scheduler pattern as prices/balances. The
    snapshot is what idle_lanes reads in the routing hot path (no CLI there), so this is how it stays fresh. Fail-open:
    an error leaves the existing snapshot in effect and is reported, never raised."""
    hours = headroom_refresh_hours()
    if hours <= 0:
        return {"skipped": "headroom_refresh_hours=0"}
    snap = headroom_snapshot_read()
    # This measures the age of a stamp persisted by another process.
    age_h = snap.get("headroom_age_hours")
    if snap.get("rows") and age_h is not None and 0 <= age_h < hours:
        return {"fresh": True, "age_hours": round(age_h, 2)}
    try:
        rows = lane_headroom(do_fetch=True)
        return {"refreshed": True, "lanes": len(rows)}
    except Exception as e:
        return {"error": str(e)[:120], "note": "existing headroom snapshot still in effect"}


def lane_headroom(do_fetch=True):
    """Read structural reader/data state per enabled lane and persist the routing snapshot.

    An absent reader and a reader returning no usable data are distinct unknown states;
    neither establishes availability or a provider capability verdict. The hot path reads
    only the persisted snapshot and never launches a probe.
    """
    from .. import lane_quota
    if not do_fetch:
        snap = headroom_snapshot_read()
        return _merge_codex_pool_health_snapshot(list(snap.get("rows") or []))
    mods = _lane_mods()
    out = []
    for ln in lanes_status()["lanes"]:
        if not ln["enabled"]:
            continue
        mod = mods.get(ln["lane"])
        report_reader = getattr(mod, "HEADROOM_REPORT_READER", None) or getattr(mod, "usage_report", None)
        reader = report_reader if callable(report_reader) else getattr(mod, "usage", None)
        reader_present = callable(reader)
        buckets, hr, gap, evidence = None, {}, None, None
        if isinstance(mod, Exception):
            gap = f"{type(mod).__name__}: {mod}"
        metadata = {}
        if reader_present:
            try:
                reported = reader()
                if callable(report_reader):
                    buckets = reported.get("buckets")
                    gap = reported.get("reason")
                    evidence = reported.get("source")
                    metadata = {key: reported.get(key) for key in ("n", "window", "uncertainty")}
                else:
                    buckets = reported
                # Shape validation is parsing: incomplete/non-finite buckets never become
                # a fabricated full gauge via bucket_headroom's legacy default.
                if buckets and all(isinstance(bucket, dict)
                                   and isinstance(bucket.get("remaining_pct"), (int, float))
                                   and not isinstance(bucket.get("remaining_pct"), bool)
                                   and math.isfinite(bucket["remaining_pct"])
                                   and _HEADROOM_PERCENT_MINIMUM <= bucket["remaining_pct"] <= _HEADROOM_PERCENT_MAXIMUM
                                   for bucket in buckets):
                    hr = lane_quota.bucket_headroom(buckets) or {}
                else:
                    gap = gap or "reader_returned_no_usable_buckets"
                    buckets = None
            except Exception as error:
                gap = f"headroom_reader_error:{type(error).__name__}"
                buckets = None
        state = (_HEADROOM_KNOWN if hr else
                 _HEADROOM_NO_DATA if reader_present else _HEADROOM_NO_READER)
        out.append({"lane": ln["lane"], "provider": ln["provider"], "remaining_pct": hr.get("remaining_pct"),
                    "reset_ts": hr.get("reset_ts"), "buckets": buckets, "known": state == _HEADROOM_KNOWN,
                    "reader_present": reader_present, "headroom_state": state,
                    "headroom_gap": gap, "headroom_source": evidence,
                    "headroom_n": metadata.get("n"), "headroom_window": metadata.get("window"),
                    "headroom_uncertainty": metadata.get("uncertainty")})
    try:
        from .. import lane_economics
        lane_economics.record_samples(out)                  # append a (pct, tokens) sample so caps self-measure over time
        abs_by = lane_economics.remaining_abs_by_lane(headroom_rows=out)   # binding ABSOLUTE tokens left, where measured
        for r in out:
            r["remaining_abs"] = abs_by.get(r["lane"])      # None until the cap is measured → score falls back to %
    except Exception:
        pass                                                # sampling is a bonus; never fail the live read over it
    try:
        # This snapshot stamp is persisted.
        config.save_state(_HEADROOM_SNAPSHOT, {"asof": time.time(), "rows": out}, loud=False)
    except Exception:
        pass                                                # persistence is a bonus; never fail the live read over it
    return _merge_codex_pool_health_snapshot(out)


def lane_summary_lines():
    """Doctor/init/overview block: lane readiness plus attributed metered fallback spend."""
    s = lanes_status()
    fallback_line = lane_metered_fallback_summary_line()
    if not any(ln["enabled"] for ln in s["lanes"]):
        return [fallback_line] if fallback_line else []
    lines = [f"subscription lanes (advisor.executor = {s['executor']}):"]
    for ln in s["lanes"]:
        if not ln["enabled"]:
            continue
        if ln["auth"] == "ok":
            state = f"🟢 ready ({ln['cli'] or ln['provider'] + ' key'})"   # CLI lanes show the binary path; key lanes show the key
            try:                                            # readiness is MEASURED, not just auth/binary presence (defect 2):
                from .. import lane_servability as _lsr      # codex printed 🟢 ready while failing 4 of 5 calls — a lane that
                _rd = _lsr.lane_readiness(ln["lane"])        # authenticates but whose recent calls FAIL is not actually ready
                if _rd["degraded"]:
                    _pct = int(round((_rd["ok_rate"] or 0) * 100))
                    state = (f"🔴 auth ok but DEGRADED — {_pct}% recent success ({_rd['ok']}/{_rd['total']})"
                             + (f"; dropped: {', '.join(_rd['rejected'])}" if _rd["rejected"] else ""))
                elif _rd["rejected"]:
                    state += f" — ⚠ no longer serving {', '.join(_rd['rejected'])} (auto-resolved to a served model)"
                if not _rd["degraded"] and _rd["total"] > _rd["ok"]:
                    state += f" — ⚠ {_rd['total'] - _rd['ok']} recent failures ({_rd['ok']}/{_rd['total']} succeeded)"
            except Exception:
                pass                                        # a readiness read must never break the lanes view
        elif ln["cli"] and ln["auth"] == "unknown":
            state = f"🟡 CLI found; login unverified — {ln['activate']} if unsure, or `spendguard lanes --probe`"
        else:
            state = f"🔴 inactive — {ln['activate']}"
        evidence = ln.get("concurrency_evidence") or {"description": "no limit seen"}
        lines.append(f"  {ln['lane']:<12} ({ln['provider']} plan): {state}; {evidence['description']}")
    lines.append("  (until a lane is active its prompts fall back to the metered API — no breakage, just billed)")
    if fallback_line:
        lines.append(fallback_line)
    return lines


def lane_metered_fallback_summary_line():
    """Name the monthly metered API subset using the existing fell_from ledger rollup, without adding it again."""
    from .. import reliability
    rows = reliability.lane_fallback_spend(since=config.month_start_utc())
    if not rows:
        return None
    total = sum(row["metered_usd"] for row in rows)
    count = sum(row["n_calls"] for row in rows)
    attribution = ", ".join(f"{row['lane']} ${row['metered_usd']:.4f} ({row['n_calls']} calls)" for row in rows)
    return (f"$0→metered fallback this month (install-wide): ${total:.4f} across {count} calls "
            f"— included in API spend, not added again; from {attribution}")


def overage_nudge_line(do_fetch=False):
    """A one-line nudge when a subscription lane's quota sits at/below the DISPLAY-warn level (_QUOTA_WARN_PCT,
    the same level the headroom bar flags yellow) — steering batchable comprehension onto whichever $0 lanes
    still have headroom rather than paying overage or burning Claude sub-agents (which are Claude-only and bill
    the Max plan). This is DISPLAY advice, not a routing decision — routing has its own quota-aware exclusion.
    None when every KNOWN lane is above the warn level (a lane whose provider exposes no quota surface is
    'unknown', never counted as 'low').

    Cheap by default: reads the persisted headroom snapshot (do_fetch=False) — no status CLI — so it is safe to
    call from `doctor`, the receipt, or a session-start hook."""
    low = [(r["lane"], int(r["remaining_pct"])) for r in lane_headroom(do_fetch=do_fetch)
           if r.get("known") and r.get("remaining_pct") is not None and int(r["remaining_pct"]) <= _QUOTA_WARN_PCT]
    if not low:
        return None
    low.sort(key=lambda lr: lr[1])
    names = ", ".join(f"{ln} {rp}% left" for ln, rp in low)
    # The guidance is the same whichever lane is low, so it needs no per-lane branch: sub-agents are Claude-only
    # regardless, and the fix is always "fan the batchable work across whichever $0 lanes still have headroom".
    return (f"⚠ plan quota low ({names}) — route batchable comprehension / doc-mining to a $0 lane that still has "
            f"headroom (Claude sub-agents are Claude-only and bill the Max plan): `spendguard comprehend <globs> "
            f"--intent <job>`, `spendguard ask`, or a script calling _execution_accessors.resolve_call(reasoning='best-value'). "
            f"`spendguard lanes --usage` for detail.")


def set_declared_lane_model(lane: str, model: str, *, tier: str | None = None) -> int:
    """Validate and persist the existing lane model declaration without clobbering other tiers."""
    from .. import config as _cfg, model_catalog, tier_config, route_utility
    if lane not in reference_data_accessors.resolve_lanes():
        print(f"unknown lane {lane!r} — known lanes: {', '.join(reference_data_accessors.resolve_lanes())}")
        return 2
    if model_catalog.model_record(model) is None:
        print(f"refusing: {model!r} is not in the model catalog — a lane model must be catalogued so its "
              f"lane→metered crosswalk has one authoring SSOT. Add the model and its lane_spellings through "
              f"model_catalog.author_catalog_records(layer='seed'), "
              f"then re-run.")
        return 2
    if not tier_config._model_is_priced(model):
        print(f"refusing: {model!r} is not priced — a lane model must be priced (so lane VALUE + metered fallback "
              f"are cost-visible). Run `spendguard sync-prices`, or use `spendguard price` WITH A SOURCE, then re-run.")
        return 2
    cur = _cfg._cfg_get("advisor", "lane_models", {}) or {}
    if tier:
        entry = dict(cur.get(lane)) if isinstance(cur.get(lane), dict) else {}
        entry[tier] = model
        newval = {**cur, lane: entry}
    else:
        newval = {**cur, lane: model}
    tier_config._write_advisor_cfg("lane_models", newval)
    print(f"advisor.lane_models[{lane!r}]{('[' + repr(tier) + ']') if tier else ''} = {model!r}   → {_cfg.CONFIG_JSON}")
    _served = [g for g in route_utility.tiers() if model in route_utility.tier_models(g)]
    if _served:
        print(f"  serves `--tier` group(s): {', '.join(_served)}")
    else:
        print(f"  ⚠ {model!r} is in no advisor.tiers group yet → this lane serves no `--tier` fan. "
              f"Add it: `spendguard tiers set <group> {model}`.")
    return 0


def _print_lane_reprobe_results():
    from .. import lane_servability                     # lane calls); a model that came back self-heals out of unserved
    _any = False
    for _ln, _r in lane_servability.refresh_lane_servability(reprobe=True).items():
        if _r.get("recovered"):
            _any = True
            print(f"  {_ln:<12} recovered: {', '.join(_r['recovered'])} (back to served)")
        if _r.get("rejected"):
            print(f"  {_ln:<12} still unserved: {', '.join(_r['rejected'])}")
    if not _any:
        print("  no lane-model recoveries this pass.")


def _run_lane_bulk_gate_cli(tasks, intent, system, lanes, tier, refuse, quality_bar, schema, eval_model, estimate=False):
    import json as _json
    from ..interface import route_capability_thread_streams
    from ..manage.admission import admission_accessors as _admission

    from ..manage.routing import lane_balance
    try:
        with route_capability_thread_streams(sys.stderr, None):
            runner = lane_balance.lane_bulk_gate_plan if estimate else lane_balance.lane_bulk_gate_workflow
            result = runner(tasks, intent, system=system, lanes=lanes, tier=tier,
                            refuse_billed=refuse, quality_bar=quality_bar, schema=schema, eval_model=eval_model)
    except Exception as error:
        record, code = _lane_refusal_accessors.resolve_lane_refusal_record(error, intent=intent, count=len(tasks),
                                           threshold=_admission.resolve_preview_max(),
                                           signature=getattr(error, "signature", None),
                                           gate_status_reason=getattr(error, "gate_status", {}).get("reason"))
        print(_json.dumps(record))
        print(str(error), file=sys.stderr)
        return code
    print(_json.dumps(result))
    return 0


def _read_lane_bulk_input(path):

    try:
        return Path(path).read_text()
    except (OSError, UnicodeError) as error:
        raise _lane_refusal_accessors.resolve_lane_bulk_input_error()(str(error)) from error


def _parse_lane_bulk_schema(path):
    import json

    try:
        return json.loads(_read_lane_bulk_input(path))
    except json.JSONDecodeError as error:
        raise _lane_refusal_accessors.resolve_lane_bulk_input_error()(str(error)) from error


def _run_lane_bulk_cli(argv):
    import json

    try:
        return _run_lane_bulk_cli_inner(argv)
    except Exception as error:
        record, code = _lane_refusal_accessors.resolve_lane_refusal_record(error, intent=None, count=None, threshold=None, signature=None)
        if any(flag in argv for flag in (registered_cli_option_token('lanes/--jsonl'),
                                         registered_cli_option_token('lanes/--json'))):
            print(json.dumps(record))
        print(str(error), file=sys.stderr)
        return code


def _run_lane_bulk_cli_inner(argv):
    import json as _json
    from ..cli_arguments import cli_option_value_after
    rest = argv[argv.index(registered_cli_option_token('lanes/--bulk')) + 1:]

    file_p = cli_option_value_after(rest, registered_cli_option_token('lanes/--file'))
    ck_p = cli_option_value_after(rest, registered_cli_option_token('lanes/--checkpoint'))
    out_p = cli_option_value_after(rest, registered_cli_option_token('lanes/--out'))
    sys_p = cli_option_value_after(rest, registered_cli_option_token('lanes/--system'))
    sysfile_p = cli_option_value_after(rest, registered_cli_option_token('lanes/--system-file'))
    tier_p = cli_option_value_after(rest, registered_cli_option_token('lanes/--tier'))   # capability GROUP (advisor.tiers) → confine the fan-out to it
    gate_sig_p = cli_option_value_after(rest, registered_cli_option_token('lanes/--gate-sig'))
    quality_bar_p = cli_option_value_after(rest, registered_cli_option_token('lanes/--quality-bar'))
    schema_file_p = cli_option_value_after(rest, registered_cli_option_token('lanes/--schema-file'))
    eval_model_p = cli_option_value_after(rest, registered_cli_option_token('lanes/--eval-model'))
    hedge_p = cli_option_value_after(rest, registered_cli_option_token('lanes/--hedge-ms'))  # tail-hedge window (ms): race a straggling per-unit miss onto
    #                                                   another healthy $0 lane in the SAME fan (spare-capacity-gated
    #                                                   inside bulk_delegate; the hedge always runs no_fallback, so it
    #                                                   can only cost a free lane miss). Absent → the config default (off).
    lanes_p = (cli_option_value_after(rest, registered_cli_option_token('lanes/--lanes')) or os.environ.get("SPENDGUARD_BULK_LANES")
               or config._cfg_get("advisor", "bulk_lanes", None))  # CSV lane subset → CONFINE the fan; now a
    #    PERSISTENT config (advisor.bulk_lanes) too, not only the env, so 'bulk work skips the Anthropic lane' can
    #    be set once (e.g. "codex,gemini,zai-coding") instead of exported in every shell/LaunchAgent
                                                      # (bulk_delegate lanes=), fail-closed: a caller picks e.g.
                                                      # "zai-coding,codex,gemini" to keep a job off a lane its
                                                      # output does not suit. --lanes wins; else the env default
                                                      # (a caller that cannot add the flag, e.g. symgrep's
                                                      # hardened describe spawn, sets SPENDGUARD_BULK_LANES).
    opt_vals = {v for v in (file_p, ck_p, out_p, sys_p, sysfile_p, tier_p, hedge_p, lanes_p, gate_sig_p, quality_bar_p, schema_file_p, eval_model_p) if v}  # opt values are NOT the positional intent
    pos = [a for a in rest if not a.startswith("--") and a not in opt_vals]
    intent = pos[0] if pos else None
    if not intent:
        raise _lane_refusal_accessors.resolve_lane_bulk_input_error()("bulk intent is required")
    else:
        src = _read_lane_bulk_input(file_p) if file_p else sys.stdin.read()
        _jsonl = any(a == registered_cli_option_token('lanes/--jsonl') for a in rest)    # exact flag match (rest is argv list): one JSON-encoded task
        if _jsonl:                                     # per line → MULTI-LINE bodies survive (plain-line splitting
            from spendguard.platform import iter_jsonl_records
            tasks, _bad = [], 0                        # mangles a function body — symgrep's describe corpus)
            for ln in iter_jsonl_records(src):
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    t = _json.loads(ln)
                except Exception:
                    _bad += 1                          # malformed JSONL line = a DROPPED task → count it, never silent
                    continue
                if isinstance(t, str) and t:
                    tasks.append(t)
                else:
                    _bad += 1                          # non-string / empty JSON value is also a dropped task
            if _bad:

                raise _lane_refusal_accessors.resolve_lane_bulk_input_error()(f"{_bad} malformed/non-string JSONL line(s)")
        else:
            tasks = [ln.strip() for ln in src.splitlines() if ln.strip()]
        if not tasks:

            raise _lane_refusal_accessors.resolve_lane_bulk_input_error()("no tasks (empty --file / stdin)")
        else:
            from .. import lane_balance
            system = _read_lane_bulk_input(sysfile_p) if sysfile_p else sys_p   # --system-file wins; instruction sent ONCE
            schema = _parse_lane_bulk_schema(schema_file_p) if schema_file_p else None
            refuse = any(a == registered_cli_option_token('lanes/--refuse-billed') for a in rest)
            _force = any(a == registered_cli_option_token('lanes/--force') for a in rest)
            hedge_ms = None                              # absent → bulk_delegate falls to the config default (off)
            if hedge_p is not None:
                try:
                    hedge_ms = int(hedge_p)
                except (TypeError, ValueError):
                    hedge_ms = -1
                if hedge_ms < 0:

                    raise _lane_refusal_accessors.resolve_lane_bulk_input_error()(f"--hedge-ms must be a non-negative integer; got {hedge_p!r}")
            if not ck_p and registered_cli_option_token('lanes/--gate') not in rest:
                print("  note: no --checkpoint — a crash won't resume; pass --checkpoint <path> for a durable run.", file=sys.stderr)
            _lanes = [ln.strip() for ln in lanes_p.split(",") if ln.strip()] if lanes_p else None

            from ..manage.admission import admission_accessors as _admission
            if registered_cli_option_token('lanes/--gate') in rest:
                return _run_lane_bulk_gate_cli(tasks, intent, system, _lanes, tier_p, refuse, quality_bar_p, schema, eval_model_p,
                                               estimate=registered_cli_option_token('lanes/--estimate') in rest)
            if any(a == registered_cli_option_token('lanes/--estimate') for a in rest):     # ZERO-SPEND preview: where it lands + the most-expensive-arm estimate
                e = lane_balance.estimate_fan(tasks, intent, system=system, lanes=_lanes, tier=tier_p)
                if not e.get("viable"):
                    print(f"[bulk {intent}] estimate: NOT runnable as asked — {e.get('reason')} · {e.get('note')}")
                    return 1
                else:
                    print(f"[bulk {intent}] estimate (ZERO SPEND): {e['n_tasks']} tasks · {e['n_distinct']} distinct "
                          f"call(s) · arms {', '.join(e['arms'])}\n  {e['note']}")
                return 0
            _stats = {}
            try:
                res = lane_balance.bulk_delegate(tasks, intent, system=system, checkpoint=ck_p,
                                                 refuse_billed=refuse, stats=_stats, force=_force, tier=tier_p,
                                                 lanes=_lanes, hedge_ms=hedge_ms, gate_sig=gate_sig_p, schema=schema,
                                                 eval_model=eval_model_p)
            except Exception as error:
                record, code = _lane_refusal_accessors.resolve_lane_refusal_record(error, intent=intent, count=len(tasks),
                                                   threshold=_admission.resolve_preview_max(), signature=gate_sig_p,
                                                   gate_status_reason=getattr(error, 'gate_status', {}).get('reason'),
                                                   lane=getattr(error, 'lane', None))
                if _jsonl or registered_cli_option_token('lanes/--json') in rest:
                    print(_json.dumps(record))
                print(str(error), file=sys.stderr)
                return code
            failed = next((row for row in res if not row.get('text') or row.get('fan_refused') or row.get('refusal_class') or row.get('error')), None)
            if failed:
                record, code = _lane_refusal_accessors.resolve_lane_failed_result_record(failed, intent=intent, count=len(tasks),
                                                        threshold=_admission.resolve_preview_max(), signature=gate_sig_p)
                record['completed_rows'] = sum(_lane_fan_row_completed(row) for row in res)
                record['partial_results_path'] = None
                if out_p and record['completed_rows']:
                    try:
                        partial_path = _write_lane_fan_results_atomically(out_p, tasks, res, completed_only=True)
                    except Exception as error:
                        record['partial_results_write_error'] = f"{type(error).__name__}: {error}"
                        print(f"  partial results write failed: {record['partial_results_write_error']}", file=sys.stderr)
                    else:
                        record['partial_results_path'] = partial_path
                        print(f"  partial results → {partial_path}", file=sys.stderr)
                if _jsonl or registered_cli_option_token('lanes/--json') in rest:
                    print(_json.dumps(record))
                print(record['message'], file=sys.stderr)
                return code
            if out_p:
                _write_lane_fan_results_atomically(out_p, tasks, res)
            if _jsonl or registered_cli_option_token('lanes/--json') in rest:
                for i, row in enumerate(res):
                    print(_json.dumps({"type": "task_result", "i": i, **row}))
                return 0
            spread, billed, errs = {}, 0, 0
            for r in res:
                spread[r.get("lane")] = spread.get(r.get("lane"), 0) + 1
                billed += 1 if r.get("billed") else 0
                errs += 1 if r.get("error") else 0
            served = ", ".join(f"{k}:{v}" for k, v in sorted(spread.items(), key=lambda kv: -kv[1]))
            print(f"[bulk {intent}] {len(tasks)} tasks · resumed {_stats.get('resumed', 0)} · "
                  f"dispatched {_stats.get('dispatched', len(tasks))} · spread {served} · "
                  f"{billed} billed(API-fallback) · {errs} errored")
            if out_p:
                print(f"  wrote {len(res)} results → {out_p}")
            else:
                for r in res[:3]:
                    print(f"  {r.get('lane')} · {r.get('use_name')}: "
                          + ((r.get("text") or r.get("error") or "")[:120].replace("\n", " ")))


def _print_lane_measurements(measured):
    if measured.get("status") == "unavailable":
        print(f"    evidence unavailable ({measured['error_class']})")
    elif measured["detail"]:
        print(f"    measured served: {', '.join(measured['served']) or '(none)'}; as of {measured['asof']}")
        if measured["rejected"]:
            print(f"    measured rejected: {', '.join(measured['rejected'])}")
    else:
        print("    no measured calls yet")


def print_declared_lane_catalog(catalog_rows):
    """Display declared base models and measured observations for each lane."""
    print("Lane model catalog — declared base model per lane and measured models:\n")
    print(f"  {'lane':<13}{'provider':<10}{'reasoning':<18}{'declared base model per lane':<29}{'$/1M+1M':>8}   use-names")
    for lane, row in catalog_rows.items():
        quirk = row["reasoning"]
        levels = f"({quirk['levels'][0]}..{quirk['levels'][-1]})" if quirk["levels"] else ""
        reasoning = f"{quirk['style']}{levels}"
        price = f"${row['price_1m_1m']:.2f}" if row["price_1m_1m"] is not None else "—"
        print(f"  {lane:<13}{(row['provider'] or '?'):<10}{reasoning:<18}{(row['base'] or '(unset)'):<29}{price:>8}   "
              f"{', '.join(row['use_names']) or '(no model configured)'}")
        _print_lane_measurements(row["measured"])
    print("\n  reasoning quirk: SUFFIX rides the use-name (gemini …-low/-high); PARAM/THINKING pass effort out-of-band"
          " (use-name is the base). Prices are the BASE rate for the lane's provider — effort changes token count,"
          " not $/token.")


def main(argv=None):
    argv = list(argv or [])
    if argv and argv[0] == "set-model":
        # Declare the model a subscription LANE calls with (advisor.lane_models[lane]), VALIDATED at declaration: the
        # lane must be real and the model must be catalogued + priced. `set-model <lane> <model>` sets its single model;
        # `set-model <lane> <tier> <model>` sets ONE tier of its per-tier map, preserving the others (no clobber).
        rest = argv[1:]
        if len(rest) == 2:
            lane, tier, model = rest[0], None, rest[1]
        elif len(rest) == 3:
            lane, tier, model = rest[0], rest[1], rest[2]
        else:
            print("usage: spendguard lanes set-model <lane> <model>            (the lane's single model)")
            print("       spendguard lanes set-model <lane> <tier> <model>     (one tier of its per-tier map)")
            print(f"  lanes: {', '.join(reference_data_accessors.resolve_lanes())}")
            return 2
        return set_declared_lane_model(lane, model, tier=tier)
    # The operator LANE SUMMARY + fallback/eligibility alerts are for a person reading `spendguard lanes`. The
    # lane-drain DAEMON re-invokes this same main() every cycle with --drain and NO reader (stdout/stderr → a log),
    # so printing the summary each run wrote the banner + every lane's "ready" line ~11,261 times into a 15MB
    # lane-drain.log (measured 2026-10-08). Skip the operator chatter entirely in drain/daemon mode; the drain's own
    # queue + drained lines below are the only output it needs.
    _operator_view = not any(registered_cli_option_token(flag) in argv for flag in
                             ('lanes/--drain', 'lanes/--gate', 'lanes/--jsonl', 'lanes/--json'))
    probe_exit = 0
    probe_causes = None
    command_exit = 0
    if registered_cli_option_token('lanes/--probe') in argv:
        print("probe (one tiny plan-billed prompt per enabled lane, $0):")
        probe_rows = probe()
        from .. import reliability
        probe_causes = [cause for row in probe_rows for cause in row.get("causes", [])]
        probe_exit = reliability.derive_health_outcome(probe_causes)["exit_code"]
        for r in probe_rows:
            if r.get("skipped"):
                print(f"  {r['lane']:<12} skipped: {r['skipped']}")
            else:
                row_outcome = reliability.derive_health_outcome(r.get("causes", []))
                detail = (f"answered in {r['latency']}s at $0 billed" if r["ok"] else r['error'])
                print(f"  {r['lane']:<12} {row_outcome['label']} — {detail}")
    if _operator_view:
        for line in (lane_summary_lines() or ["subscription lanes: none enabled (advisor.executor = api) — set "
                                         "advisor.executor to claude-code / codex / zai-coding / gemini / pool "
                                         "to use your plans"]):
            print(line)
    if _operator_view:
        try:                                              # defect 3: the figure that answers 'is rule #8 in force' —
            from .. import lane_eligibility                 # lane-ELIGIBLE work billed metered anyway ($0, cached verdicts)
            _le_line = lane_eligibility.summary_line()
            if _le_line:
                print("ℹ " + _le_line)
        except Exception:
            pass
    if registered_cli_option_token('lanes/--usage') in argv:                                 # per-lane PLAN QUOTA headroom (provider truth where exposed)
        import datetime
        from .. import lane_quota_cost
        token_costs = lane_quota_cost.measured_lane_token_cost()
        print("\nplan quota headroom (provider truth where read; unknown does not establish availability):")
        for h in lane_headroom():
            token_cost = token_costs.get(h["lane"], {"tokens_per_call": None, "samples": 0,
                                                     "basis": "unmeasured"})
            cost_text = (f" · quota cost {token_cost['tokens_per_call']:.0f} tok/call "
                         f"({token_cost['basis']}, n={token_cost['samples']})"
                         if token_cost["tokens_per_call"] is not None else
                         f" · quota cost {token_cost['basis']} (n={token_cost['samples']})")
            metadata_text = (f" · headroom n={h.get('headroom_n') if h.get('headroom_n') is not None else _HEADROOM_METADATA_UNKNOWN}"
                             f" window={h.get('headroom_window') if h.get('headroom_window') is not None else _HEADROOM_METADATA_UNKNOWN}"
                             f" uncertainty={h.get('headroom_uncertainty') or _HEADROOM_METADATA_UNKNOWN}")
            source_text = f" · source {h['headroom_source']}" if h.get("headroom_source") else ""
            cost_text = source_text + metadata_text + cost_text
            if not h["known"]:
                explanation = ("no reader wired (executor exposes no callable usage/headroom reader)"
                               if h.get("headroom_state") == _HEADROOM_NO_READER else
                               "reader wired but no data this run (unknown/stale)")
                gap = f" · gap {h['headroom_gap']}" if h.get("headroom_gap") else ""
                print(f"  {h['lane']:<12} ({h['provider']} plan): UNKNOWN — {explanation}{gap}{cost_text}")
                continue
            rem = int(h["remaining_pct"])
            bar = "█" * (rem // 10) + "░" * (10 - rem // 10)
            when = (" · resets " + datetime.datetime.fromtimestamp(h["reset_ts"]).strftime("%b %d %H:%M")) if h.get("reset_ts") else ""
            flag = "🟢" if rem >= _QUOTA_WARN_PCT else ("🟡" if rem > 0 else "🔴")
            print(f"  {h['lane']:<12} ({h['provider']} plan): {flag} {rem:3}% left {bar}{when}{cost_text}")
    if (registered_cli_option_token('lanes/--reprobe') in argv
            or registered_cli_option_token('lanes/--probe') in argv):
        _print_lane_reprobe_results()
    if registered_cli_option_token('lanes/--judge-eligibility') in argv:                     # defect 3: classify the UNJUDGED metered intents — opt-in SPEND,
        from .. import lane_eligibility                     # ESTIMATE-FIRST (default shows the estimate; --yes executes).
        _est = lane_eligibility.lane_eligible_report(execute=False)
        if not _est["unjudged"]:
            print(f"lane-eligibility: all metered intents judged — ${_est['eligible_usd']:.2f} of "
                  f"${_est['total_metered_usd']:.2f} realtime metered was lane-eligible and billed anyway.")
        elif registered_cli_option_token('lanes/--yes') not in argv:
            print(f"lane-eligibility: {_est['unjudged']} intent(s) (${_est['unjudged_usd']:.2f}) UNJUDGED. Classifying "
                  f"them costs ~${_est['est_judge_usd']:.4f} of metered judge calls (estimate-first). Re-run to spend: "
                  f"spendguard lanes --judge-eligibility --yes")
        else:
            _done = lane_eligibility.lane_eligible_report(execute=True)
            print(f"lane-eligibility (judged {_done['judged']} intent(s)): ${_done['eligible_usd']:.2f} of "
                  f"${_done['total_metered_usd']:.2f} realtime metered was LANE-ELIGIBLE and billed anyway "
                  f"({_done['eligible_calls']} calls, {_done['eligible_tok']} in-tok).")
            for d in _done["by_intent"][:8]:
                _mark = "LANE-ELIGIBLE" if d["eligible"] else "legit-metered"
                print(f"  ${d['usd']:>8.2f}  {_mark:<14} {d['intent']}  — {d['why']}")
    if registered_cli_option_token('lanes/--catalog') in argv:                               # the lane model catalog: use-names · provider · reasoning · $
        print()
        reference_data_accessors.resolve_main()
    if registered_cli_option_token('lanes/--learn') in argv:                                 # what the cross-lane BANDIT has learned per intent
        from .. import lane_bandit
        print()
        lane_bandit.main()
    if registered_cli_option_token('lanes/--bakeoff') in argv:                               # run ONE bake-off (2 lanes $0 + a cheap judge) to seed learning
        rest = [a for a in argv[argv.index(registered_cli_option_token('lanes/--bakeoff')) + 1:] if not a.startswith("--")]
        if len(rest) < 2:
            print('usage: spendguard lanes --bakeoff <intent> "<task>"   (needs ≥2 lanes in advisor.lane_models + a judge)')
        else:
            from .. import lane_bandit
            _intent, _task = rest[0], " ".join(rest[1:])
            r = lane_bandit.run_bakeoff(_intent, _task)
            if r and r.get("text"):
                print(f"[bake-off {_intent}] winner: {r['lane']} · {r.get('use_name')} — recorded ({r.get('why')}).")
                print("  answer: " + (r["text"][:300].replace("\n", " ")))
            else:
                print("bake-off produced no winner (need ≥2 live lanes with configured models, and a judge model).")
                command_exit = 1
    if (registered_cli_option_token('lanes/--estimate') in argv
            and registered_cli_option_token('lanes/--bulk') not in argv):                   # ZERO-SPEND: what would the bandit's judge cost?
        from .. import lane_bandit
        e = lane_bandit.estimate_judge_cost()
        per = e["per_bakeoff_usd"]
        print("\nBandit judge-cost estimate (ZERO SPEND — the 2 lane answers per bake-off are $0, plan-served):")
        print(f"  judge model      : {e['judge_model']}")
        print(f"  per bake-off     : {('$%.4f' % per) if per is not None else 'UNPRICED judge model'}"
              f"   (≤{e['in_tok_bound']:,} in + {e['out_tok_cap']} out)")
        if per is not None:
            for n, m in e["monthly"].items():
                print(f"  {n:>5} bake-offs/mo : ${m:,.2f}")
        print("  a bake-off runs only while an intent is COLD or at rate ε — exploration is nearly free here.")
    if registered_cli_option_token('lanes/--balance') in argv:                               # per-plan utilisation: which plans are hot vs idle
        from .. import lane_balance
        print(lane_balance.format_utilization())
    if registered_cli_option_token('lanes/--economics') in argv:                             # measured token caps · $/token · fee at risk this window
        from .. import lane_economics
        print()
        print(lane_economics.format_economics())
    if registered_cli_option_token('lanes/--fallback') in argv:                              # lane→metered id equivalence: a down plan must degrade, not strand
        print()
        print(reference_data_accessors.resolve_format_lane_fallback())
    if registered_cli_option_token('lanes/--fallback-spend') in argv:                        # $ actually spent falling over from down lanes (savings lost)
        from .. import reliability as _rel_fbs, config as _cfg_fbs
        _since = None
        for _i, _a in enumerate(argv):
            if _a == registered_cli_option_token('lanes/--since') and _i + 1 < len(argv):
                _since = argv[_i + 1]
        _since = _since or _cfg_fbs.month_start_utc()
        _rows = _rel_fbs.lane_fallback_spend(since=_since)
        print(f"\nmetered $ spent FALLING OVER from a down $0 lane since {_since} (the $0 savings lost — re-login to restore):")
        if not _rows:
            print("  (none) — every $0 lane served its own work, or the ledger predates fell_from tracking")
        for _r in _rows:
            print(f"  {_r['lane']:<14} ${_r['metered_usd']:>9.4f}  across {_r['n_calls']:>5} call(s)  "
                  f"→ fix: {_rel_fbs.lane_login_hint(_r['lane']) or 're-login this lane'}")
        _tot = round(sum(_r['metered_usd'] for _r in _rows), 4)
        if _rows:
            print(f"  {'TOTAL':<14} ${_tot:>9.4f}  — metered spend that a logged-in lane would have served at $0")
    if registered_cli_option_token('lanes/--reasoning-map') in argv:                         # lane→metered REASONING equivalence: same model, equal-or-greater effort
        print()
        print(reference_data_accessors.resolve_format_map())
    if registered_cli_option_token('lanes/--propose') in argv:                               # model PROPOSES acceptable substitutes for an intent (PENDING)
        rest = [a for a in argv[argv.index(registered_cli_option_token('lanes/--propose')) + 1:] if not a.startswith("--")]
        if len(rest) < 2:
            print("usage: spendguard lanes --propose <intent> <primary_model>   (needs advisor.lane_models set)")
        else:
            from .. import lane_balance
            res = lane_balance.propose_substitutes(rest[0], rest[1])
            print(f"proposed for {rest[0]!r} (PENDING — confirm to use): {res['acceptable'] or 'none'}")
            if res.get("rationale"):
                print("  judge:", res["rationale"][:200])
            if res["acceptable"]:
                print(f"  confirm with:  spendguard lanes --confirm {rest[0]} <substitute>")
    if registered_cli_option_token('lanes/--confirm') in argv:                               # the CONFIRM-ONCE step — makes a proposed substitute usable
        rest = [a for a in argv[argv.index(registered_cli_option_token('lanes/--confirm')) + 1:] if not a.startswith("--")]
        if len(rest) < 2:
            print("usage: spendguard lanes --confirm <intent> <substitute>")
        else:
            from .. import lane_balance
            print(f"confirmed for {rest[0]!r}: {lane_balance.confirm_substitute(rest[0], rest[1])}")
    if registered_cli_option_token('lanes/--delegate') in argv:                              # offload ONE task to the cheapest viable idle lane ($0)
        rest = argv[argv.index(registered_cli_option_token('lanes/--delegate')) + 1:]
        task = " ".join(a for a in rest if not a.startswith("--")).strip()
        if not task:
            print('usage: spendguard lanes --delegate "<task>"   (needs advisor.lane_models set)')
        else:
            from .. import lane_balance
            r = lane_balance.delegate(task, refuse_billed=registered_cli_option_token('lanes/--refuse-billed') in rest)
            if r.get("text"):
                flag = f"BILLED ${r.get('cost')}" if r.get("billed") else "$0 on-plan"
                print(f"[delegated → {r['lane']} · {r['model']} · {flag}]\n{r['text']}")
                if r.get("fallback_notice"):
                    print(f"⚠ {r['fallback_notice']}")
            else:
                print(f"delegate failed: {r.get('error')}")
                command_exit = 1
    if registered_cli_option_token('lanes/--bulk') in argv:
        bulk_exit = _run_lane_bulk_cli(argv)
        if bulk_exit is not None:
            if bulk_exit == 1 and registered_cli_option_token('lanes/--estimate') in argv:
                from .. import reliability
                probe_causes = probe_causes or []
                probe_causes.append({"kind": "unreviewed", "source": "bulk estimate",
                                     "reason": "bulk estimate was not runnable"})
                return reliability.derive_health_outcome(probe_causes)["exit_code"]
            # Preserve specific bulk refusal codes outside the health outcome contract.
            return bulk_exit or command_exit or probe_exit
    if registered_cli_option_token('lanes/--enqueue') in argv:                               # DURABLY append tasks (never blocks) — drain them later
        from .. import lane_queue
        rest = argv[argv.index(registered_cli_option_token('lanes/--enqueue')) + 1:]

        def _qval(flag):
            return rest[rest.index(flag) + 1] if (flag in rest and rest.index(flag) + 1 < len(rest)) else None
        file_p, prio_p = _qval(registered_cli_option_token('lanes/--file')), _qval(registered_cli_option_token('lanes/--priority'))
        opt_vals = {v for v in (file_p, prio_p) if v}
        pos = [a for a in rest if not a.startswith("--") and a not in opt_vals]
        intent = pos[0] if pos else None
        if not intent:
            print('usage: spendguard lanes --enqueue <intent> [--file tasks.txt] [--priority N]   (tasks: --file or stdin)')
        else:
            src = _read_lane_bulk_input(file_p) if file_p else sys.stdin.read()
            tasks = [ln.strip() for ln in src.splitlines() if ln.strip()]
            ids = lane_queue.enqueue_many(intent, tasks, priority=int(prio_p or 0))
            d = lane_queue.queue_depth()
            print(f"enqueued {len(ids)} task(s) for {intent!r} (priority {int(prio_p or 0)}) — "
                  f"queue now {d.get('pending', 0)} pending. Drain with:  spendguard lanes --drain")
    if registered_cli_option_token('lanes/--drain') in argv:                                 # process the durable queue onto idle lanes ($0 plan-served)
        from .. import lane_queue
        rest = argv[argv.index(registered_cli_option_token('lanes/--drain')) + 1:]

        def _dval(flag):
            return rest[rest.index(flag) + 1] if (flag in rest and rest.index(flag) + 1 < len(rest)) else None
        batch_p, ceil_p = _dval(registered_cli_option_token('lanes/--batch')), _dval(registered_cli_option_token('lanes/--ceiling'))
        forever = registered_cli_option_token('lanes/--forever') in rest
        d0 = lane_queue.queue_depth()
        print(f"queue: {d0.get('pending', 0)} pending · {d0.get('leased', 0)} leased · "
              f"{d0.get('done', 0)} done · {d0.get('failed', 0)} failed")
        pg = lane_queue.purge() if lane_queue.purge_due() else {}   # DECOUPLED from the cycle: purge is O(terminal rows),
        #    leasing is O(batch) — running the big archive+delete every 300s was the 4-min-CPU cause. Now at most hourly
        #    (purge_due); an operator can always force it with `spendguard lanes --purge`.
        if pg.get("archived"):
            print(f"  purged {pg['archived']} old terminal row(s) → {pg.get('archive')}")
        if not d0.get("pending") and not d0.get("leased") and not forever:
            print("nothing to drain.")
        else:
            s = lane_queue.drain(batch=int(batch_p) if batch_p else None,
                                 load_ceiling=float(ceil_p) if ceil_p else None, forever=forever)
            print("drain status: %s" % s.get("skipped", "processed"))
            spread = ", ".join(f"{k}:{v}" for k, v in sorted(s["by_lane"].items(), key=lambda kv: -kv[1]))
            print(f"drained: {s['ran']} ran · {s['done']} done · {s['failed']} failed · "
                  f"{s['billed']} billed(API-fallback) · lanes {spread or '—'}")
            d1 = lane_queue.queue_depth()
            print(f"queue now: {d1.get('pending', 0)} pending · {d1.get('leased', 0)} leased · "
                  f"{d1.get('done', 0)} done · {d1.get('failed', 0)} failed")
    if registered_cli_option_token('lanes/--queue') in argv:                                 # just the queue depth (is anything backlogged?)
        from .. import lane_queue
        d = lane_queue.queue_depth()
        print(f"lane queue: {d.get('pending', 0)} pending · {d.get('leased', 0)} leased · "
              f"{d.get('done', 0)} done · {d.get('failed', 0)} failed")
        print(f"re-executions after collection: {d.get('resubmitted_enqueues', 0)} · "
              f"claim joins in flight: {d.get('claim_inflight_joins', 0)} · "
              f"claim joins of finished uncollected rows: {d.get('claim_finished_joins', 0)}")
        print(registered_cli_option_token("lanes/--queue", "help"))
    if registered_cli_option_token('lanes/--purge') in argv:                                 # archive+remove OLD terminal rows so the queue stays bounded
        from .. import lane_queue
        pg = lane_queue.purge()
        if pg.get("error"):
            print(f"purge failed: {pg['error']}")
            command_exit = 1
        else:
            print(f"purged {pg.get('archived', 0)} old terminal row(s)"
                  + (f" → {pg['archive']}" if pg.get("archive") else " (none old enough yet)"))
    if registered_cli_option_token('lanes/--migrate-queue-db') in argv:                      # ONE-TIME: move lane_queue out of the spend.db ledger into
        from .. import lane_queue                            # its own lane_queue.db + drop the old table (idempotent)
        r = lane_queue.migrate_from_ledger()
        if r.get("error"):
            print(f"queue-db migration failed: {r['error']}")
            command_exit = 1
        else:
            print(f"queue-db migration: {r.get('note')}")
    if command_exit:
        return command_exit
    if probe_causes is None:
        return 0
    from .. import reliability
    return reliability.derive_health_outcome(probe_causes)["exit_code"]


from . import platform_accessors as _platform_accessors

_platform_accessors.set__last_probe_ok_resolver(lambda *args, **kwargs: _last_probe_ok(*args, **kwargs))
_platform_accessors.set_lane_auth_status_resolver(lambda *args, **kwargs: lane_auth_status(*args, **kwargs))
_platform_accessors.set_lane_headroom_resolver(lambda *args, **kwargs: lane_headroom(*args, **kwargs))
_platform_accessors.set_lane_summary_lines_resolver(lambda *args, **kwargs: lane_summary_lines(*args, **kwargs))
_platform_accessors.set_lanes_status_resolver(lambda *args, **kwargs: lanes_status(*args, **kwargs))
_platform_accessors.set_overage_nudge_line_resolver(lambda *args, **kwargs: overage_nudge_line(*args, **kwargs))
_platform_accessors.set_probe_resolver(lambda *args, **kwargs: probe(*args, **kwargs))
_platform_accessors.set_refresh_headroom_if_stale_resolver(
    lambda *args, **kwargs: refresh_headroom_if_stale(*args, **kwargs)
)
