"""Read-only evidence for the shared exact-route admission state gates.

Each gate is evaluated independently so an unavailable evidence source is
reported as a named gap rather than silently turned into a negative result.
An active rejection mark remains decisive, while recorded observations retain
their separate historical meaning. The resulting evidence is a snapshot;
request-specific admission and ranking still happen at dispatch time.
"""

from importlib import import_module as _route_lazy_import


def _recorded_route_auth(lane):
    """Check executable availability before trusting recorded authentication.

    The shared presence check follows the same CLI-versus-key distinction as
    admission. A cached successful probe cannot make a removed CLI executable.
    A missing probe can still be supported by an existing credential artifact;
    neither source is available when a CLI lane lacks its binary.
    """
    import json
    from spendguard.store.reference_data import lane_spec
    from spendguard.platform import route_lane_cli_presence, route_probe_cache_path

    spec = lane_spec(lane) or {}
    has_bin, cli = route_lane_cli_presence(spec)
    if has_bin and not cli:
        return "binary-missing"
    path = route_probe_cache_path()
    try:
        probes = json.loads(path.read_text())
    except FileNotFoundError:
        probes = {}
    record = probes.get(lane)
    if record is not None:
        if not isinstance(record, dict) or not isinstance(record.get("ok"), bool):
            raise ValueError("invalid recorded lane probe")
        return record["ok"]
    if any(path.exists() for path in spec.get("creds", ())):
        return True
    return None


def _offline_route_headroom(lane):
    from spendguard.store.reference_data import lane_spec
    from spendguard.manage.admission import route_shed_lanes, route_headroom_threshold
    from spendguard.platform import route_lane_headroom

    if lane in route_shed_lanes():
        return False
    rows = route_lane_headroom(do_fetch=False)
    row = next((item for item in rows if item.get("lane") == lane), None)
    if row and row.get("known") and row.get("remaining_pct") is not None:
        if float(row["remaining_pct"]) <= route_headroom_threshold():
            return False
        if not (lane_spec(lane) or {}).get("subagent_host"):
            return True
    return None


def _offline_route_readiness_values(lane, provider):
    reliability = _route_lazy_import("spendguard.analyze.measurement.reliability")
    def read_health():
        reds = reliability.health_reds(read_only=True, resources=[("lane", lane), ("metered", provider)])
        return not any((row.get("kind") == "lane" and row.get("resource") == lane)
                       or (row.get("kind") == "metered" and row.get("resource") == provider) for row in reds)

    reads = {"health": read_health, "auth": lambda: _recorded_route_auth(lane),
             "headroom": lambda: _offline_route_headroom(lane)}
    values, errors = {}, {}
    for name, reader in reads.items():
        try:
            values[name] = reader()
        except Exception as error:
            from spendguard.analyze.cost_estimation import stop_or_locked
            if stop_or_locked(error):
                raise
            values[name], errors[name] = None, type(error).__name__
    binary_missing = values["auth"] == "binary-missing"
    if binary_missing:
        values["auth"] = False
    return values, errors, binary_missing


def _exact_route_gate_evidence(lane, provider, model, marked, mark_error=None):
    from spendguard.generate.execution import (exact_route_executor_spec, exact_route_lane_cooling,
                                               exact_route_model_cooling, exact_lane_state_gates)

    def executor_enabled():
        enabled, module, package = exact_route_executor_spec(lane, provider)
        if enabled:
            import importlib
            importlib.import_module(f".{module}", package)
        return enabled

    values, errors, binary_missing = _offline_route_readiness_values(lane, provider)
    for name, reader in (("executor-disabled", executor_enabled),
                         ("lane-cooling", lambda: exact_route_lane_cooling(lane)),
                         ("cooling", lambda: exact_route_model_cooling(lane, model))):
        try:
            values[name] = reader()
        except Exception as error:
            from spendguard.analyze.cost_estimation import stop_or_locked
            if stop_or_locked(error):
                raise
            values[name], errors[name] = None, type(error).__name__
    enabled, cooling = values.pop("executor-disabled"), values.pop("cooling")
    values["lane_cooling"] = values.pop("lane-cooling")
    if mark_error:
        errors["marked-unserved"] = mark_error
    state = exact_lane_state_gates(enabled=enabled, marked_unserved=marked,
                                              model_cooling=cooling, **values)
    for name in ("auth", "headroom"):
        if values[name] is None and name not in errors:
            state[name]["status"] = "NOT_EVALUATED"
    for name, error in errors.items():
        state[name]["error_class"] = error
    failed = next((name for name, result in state.items() if result["status"] == "fail"), None)
    failed = _name_missing_route_binary(state, binary_missing, failed)
    unknown = next((name for name, result in state.items() if result["status"] == "unknown"), None)
    return {"gates": {"executor_enabled": enabled, "marked_unserved": marked, "model_cooling": cooling,
                      "state": state},
            "selection_exclusion": failed or (f"{unknown}: unavailable" if unknown else None)}


def _name_missing_route_binary(state, binary_missing, failed):
    if binary_missing:
        state["auth"]["reason"] = "binary-missing"
        if failed == "auth":
            return "binary-missing"
    return failed



def _collect_offline_route_lane(lane, provider, model, report, observed_lane_models, route_lane_base, request_conditions):
    marked = report._exact_route_active_mark(lane, provider, model)
    mark_error = marked.get("error_class") if marked and marked["status"] == "unavailable" else None
    if mark_error:
        marked = None
    try:
        gates = _exact_route_gate_evidence(lane, provider, model, None if mark_error else marked is not None, mark_error)
        gates["gates"]["request_dependent"] = list(request_conditions)
        gates["conditions"] = [name for name, result in gates["gates"]["state"].items()
                               if result["status"] == "NOT_EVALUATED"] + list(request_conditions)
    except Exception as exc:
        from spendguard.analyze.cost_estimation import stop_or_locked
        if stop_or_locked(exc):
            raise
        return report._exact_route_lane_unavailable(lane, provider, model, type(exc).__name__)
    observation = _read_offline_route_observation(observed_lane_models, lane)
    if marked is not None:
        return _marked_route_with_history(marked, observation, model, gates)
    states = [result["status"] for result in gates["gates"]["state"].values()]
    if observation.get("status") == "unavailable" and "fail" not in states:
        return {**report._exact_route_lane_unavailable(lane, provider, model, observation["error_class"]), **gates}
    detail = observation.get("detail", {}).get(model, {})
    verdict = report._exact_route_observation_verdict(model, observation, detail)
    if "fail" in states:
        verdict = "rejected"
    elif "unknown" in states:
        verdict = "unavailable"
    return {"lane": lane, "provider": provider, "declared_base": route_lane_base(lane) == model,
            "status": "measured", "verdict": verdict, "recent_ok": detail.get("recent_ok", 0),
            "recent_fail": detail.get("recent_fail", 0), "total_ok": detail.get("total_ok", 0),
            "last_ok": detail.get("last_ok"), "last_fail": detail.get("last_fail"),
            "shift": detail.get("shift", False), "asof": observation.get("asof"),
            "cost_axis": "plan-covered ($0 billed)",
            **_route_observation_error(observation),
            **gates}


def _read_offline_route_observation(observed_lane_models, lane):
    try:
        return observed_lane_models(lane, explicit_subscription=True)
    except Exception as exc:
        from spendguard.analyze.cost_estimation import stop_or_locked
        if stop_or_locked(exc):
            raise
        return {"status": "unavailable", "error_class": type(exc).__name__}


def _marked_route_with_history(marked, observation, model, gates):
    """Keep prior successful executions distinct from a current rejection.

    A failed observation read is unknown rather than a zero-success history.
    The mark continues to reject the lane even if that historical read fails.
    """
    detail = observation.get("detail", {}).get(model, {})
    total_ok = detail.get("total_ok", 0) if observation.get("status") != "unavailable" else None
    return {**marked, "total_ok": total_ok, **_route_observation_error(observation), **gates}


def _route_observation_error(observation):
    return ({"observation_error_class": observation["error_class"]}
            if observation.get("status") == "unavailable" else {})
