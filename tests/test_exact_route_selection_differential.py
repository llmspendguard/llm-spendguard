"""Compare pre-dispatch selection against the frozen main adapter implementation."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-exact-route-selection-differential-")
import ast
import itertools
from pathlib import Path
from unittest.mock import patch


def _selection_probe_from_adapter_source(path, namespace):
    tree = ast.parse(path.read_text())
    node = next(item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name == "_call_once")
    index = next(i for i, item in enumerate(node.body)
                 if isinstance(item, ast.If) and ast.unparse(item.test) == "_lane is None and prov == 'gemini'")
    node.body.insert(index, ast.Return(value=ast.Tuple(elts=[ast.Name(id="_lane", ctx=ast.Load()),
                                                           ast.Name(id="_lane_refusal_reason", ctx=ast.Load())],
                                                      ctx=ast.Load())))
    scope = dict(namespace)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(path), "exec"), scope)
    return scope[node.name], scope


def _mark_probe_from_adapter_source(path, namespace):
    tree = ast.parse(path.read_text())
    node = next(item for item in tree.body
                if isinstance(item, ast.FunctionDef) and item.name == "_resolve_lane_drop_preflight")
    scope = dict(namespace)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(path), "exec"), scope)
    return scope[node.name], scope


def _capture_mark_probe(probe, model):
    try:
        return probe(model, True, False, False, True, None, None)
    except Exception as exc:
        return type(exc)


def verify_ready_gate_differential():
    from spendguard import reliability
    from spendguard.manage.admission import plan_admission

    fixture = Path(__file__).resolve().parent / "fixtures" / "plan_admission_b50ad492.py.txt"
    tree = ast.parse(fixture.read_text())
    node = next(item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name == "_ready")
    scope = dict(vars(plan_admission))
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(fixture), "exec"), scope)
    lane, provider = "differential-lane", "differential-provider"
    cells = 0
    for red, cooling, enabled, auth, risk in itertools.product(
            (False, True), (False, True), (False, True), ("ok", "unknown", "missing"), (False, True)):
        rows = [{"kind": "lane", "resource": lane}] if red else []
        status = {"lanes": [{"lane": lane, "enabled": enabled, "auth": auth}]}
        risk_row = {"at_risk": risk, "known": True}
        scope["lane_risk"] = lambda _lane, result=risk_row: result
        with (patch.object(reliability, "health_reds", return_value=rows),
              patch.object(plan_admission._execution_accessors, "resolve__lane_cooling", return_value=cooling),
              patch.object(plan_admission._platform_accessors, "resolve_lanes_status", return_value=status),
              patch.object(plan_admission.reference_data_accessors, "resolve_lane_provider", return_value=provider),
              patch.object(plan_admission, "lane_risk", return_value=risk_row)):
            before, after = scope["_ready"](lane), plan_admission._ready(lane)
        assert before == after, (red, cooling, enabled, auth, risk, before, after)
        cells += 1
    print(f"[OK] frozen readiness differential: {cells} cells")


def verify_shared_readiness_gate_evidence():
    from spendguard.generate.execution import adapters

    for value, expected in ((True, "pass"), (False, "fail"), (None, "unknown")):
        result = adapters._exact_lane_state_gates(health=value, auth=value, headroom=value)
        for name in ("health", "auth", "headroom"):
            assert result[name] == {"status": expected, "evidence": value}
    print("[OK] shared readiness gates preserve pass, fail, and unknown evidence")


def verify_joint_lane_selection_differential():
    """Exercise the complete cross-product through admission, preflight and dispatch selection."""
    from spendguard import lane_balance, models, reliability, route_utility
    from spendguard.analyze.measurement import lane_servability
    from spendguard.generate.execution import adapters
    from spendguard.manage.admission import plan_admission
    from spendguard.store.reference_data import model_catalog

    fixture_dir = Path(__file__).resolve().parent / "fixtures"
    old_ready_tree = ast.parse((fixture_dir / "plan_admission_b50ad492.py.txt").read_text())
    old_ready_scope = dict(vars(plan_admission))
    old_nodes = [node for node in old_ready_tree.body if isinstance(node, ast.FunctionDef) and node.name in
                 {"_ready", "_best_ready_alt_lane", "_admission_base_reason", "_admission_reason_class", "decide"}]
    exec(compile(ast.fix_missing_locations(ast.Module(body=old_nodes, type_ignores=[])),
                 str(fixture_dir / "plan_admission_b50ad492.py.txt"), "exec"), old_ready_scope)
    old_source = fixture_dir / "adapters_b50ad492.py.txt"
    new_source = Path(adapters.__file__)
    old_select, old_select_scope = _selection_probe_from_adapter_source(old_source, vars(adapters))
    new_select, new_select_scope = _selection_probe_from_adapter_source(new_source, vars(adapters))
    old_mark, old_mark_scope = _mark_probe_from_adapter_source(old_source, vars(adapters))
    new_mark, new_mark_scope = _mark_probe_from_adapter_source(new_source, vars(adapters))
    lane, provider, model = "differential-lane", "differential-provider", "differential-model"
    fake_lane = (lane, object())
    cells = 0
    for marked, cooling, lane_cooling, red, auth, risk, read_failure in itertools.product(
            (False, True),
            (False, True), (False, True), (False, True), ("ok", "unknown", "missing"),
            (False, True), (False, True)):
        risk_row = {"at_risk": risk, "known": True}
        primary = "differential-primary"
        primary_risk = {"at_risk": True, "known": True, "capped": True}
        risk_for = lambda item, p=primary, pr=primary_risk, rr=risk_row: pr if item == p else rr
        old_ready_scope["lane_risk"] = risk_for
        for scope in (old_select_scope, new_select_scope):
            scope.update(_LANES={provider: (lane, None)}, _executor=lambda: lane,
                         _lane_for=lambda *args, value=lane_cooling: None if value else fake_lane,
                         _lane_too_big=lambda *args: False,
                         _lane_model_cooling=lambda *args, value=cooling: value,
                         provider_for=lambda value: provider, PROVIDERS={provider: {}})
        for scope in (old_mark_scope, new_mark_scope):
            scope.update(_LANES={provider: (lane, None)}, _executor=lambda: lane,
                         provider_for=lambda value: provider,
                         _raise_no_metered_fallback_refusal=lambda *args: None)
        rows = [{"kind": "lane", "resource": lane}] if red else []
        status = {"lanes": [{"lane": lane, "enabled": True, "auth": auth}]}
        error = OSError("evidence unavailable") if read_failure else None
        with (patch.object(reliability, "health_reds", return_value=rows),
              patch.object(plan_admission._execution_accessors, "resolve__lane_cooling", return_value=lane_cooling),
              patch.object(plan_admission._platform_accessors, "resolve_lanes_status", return_value=status),
              patch.object(plan_admission._platform_accessors, "resolve_lane_headroom", return_value=[]),
              patch.object(plan_admission.reference_data_accessors, "resolve_lane_provider", return_value=provider),
              patch.object(plan_admission.reference_data_accessors, "resolve_lanes", return_value=[lane]),
              patch.object(plan_admission.reference_data_accessors, "resolve_lane_model_for_tier", return_value=model),
              patch.object(plan_admission._execution_accessors, "resolve_provider_for",
                           side_effect=lambda value: "primary-provider" if value == "primary-model" else provider),
              patch.object(plan_admission._execution_accessors, "resolve__LANES",
                           return_value={"primary-provider": (primary,), provider: (lane,)}),
              patch.object(lane_balance, "substitutes_for", return_value=[]),
              patch.object(route_utility, "rank_lanes", return_value=[{"lane": lane, "available": True}]),
              patch.object(plan_admission, "lane_risk", side_effect=risk_for),
              patch.object(plan_admission.config, "_cfg_get", return_value=True),
              patch.object(lane_servability, "expire_lane_unserved_marks", side_effect=error),
              patch.object(adapters._reference_data_accessors, "resolve_lane_unserved_ids",
                           return_value=[model] if marked else []),
              patch.object(models, "canonical_model_id", side_effect=lambda value: value),
              patch.object(model_catalog, "model_record", return_value={})):
            results = []
            for decide, mark, select in ((old_ready_scope["decide"], old_mark, old_select),
                                         (plan_admission.decide, new_mark, new_select)):
                decision = decide("primary-model", "differential-intent")
                if decision["action"] != "redirect":
                    results.append((decision["action"], decision.get("lane")))
                    continue
                preflight = _capture_mark_probe(mark, f"{provider}:{model}")
                if isinstance(preflight, type):
                    results.append(("error", preflight))
                elif preflight[1]:
                    results.append(("selected", None))
                else:
                    selection = select(preflight[0], "prompt", max_tokens=1)
                    results.append(("selected", selection[0][0] if selection[0] else None))
        assert results[0] == results[1], (marked, cooling, lane_cooling, red, auth, risk, read_failure, results)
        cells += 1
    print(f"[OK] frozen selected-lane differential: {cells} joint cells")


def verify_exact_route_selection_differential():
    from spendguard.generate.execution import adapters
    from spendguard import models
    from spendguard.analyze.measurement import lane_servability
    from spendguard.store.reference_data import model_catalog

    root = Path(__file__).resolve().parent
    original, old_scope = _selection_probe_from_adapter_source(root / "fixtures" / "adapters_b50ad492.py.txt", vars(adapters))
    modified, new_scope = _selection_probe_from_adapter_source(Path(adapters.__file__), vars(adapters))
    lane, provider, model = "differential-lane", "differential-provider", "differential-model"
    fake_lane = (lane, object())
    for enabled, cooling, too_big in itertools.product((False, True), repeat=3):
        for scope in (old_scope, new_scope):
            scope.update(_LANES={provider: (lane, None)}, _executor=lambda enabled=enabled: lane if enabled else "api",
                         _lane_for=lambda *args, enabled=enabled: fake_lane if enabled else None,
                         _lane_too_big=lambda *args, too_big=too_big: too_big,
                         _lane_model_cooling=lambda *args, cooling=cooling: cooling,
                         provider_for=lambda value: provider, PROVIDERS={provider: {}})
        with (patch.object(models, "canonical_model_id", side_effect=lambda value: value),
              patch.object(model_catalog, "model_record", return_value={})):
            before = original(f"{provider}:{model}", "prompt", max_tokens=1)
            after = modified(f"{provider}:{model}", "prompt", max_tokens=1)
        assert before == after, (enabled, cooling, too_big, before, after)
    old_mark, old_mark_scope = _mark_probe_from_adapter_source(root / "fixtures" / "adapters_b50ad492.py.txt", vars(adapters))
    new_mark, new_mark_scope = _mark_probe_from_adapter_source(Path(adapters.__file__), vars(adapters))
    for enabled, marked, read_failure in itertools.product((False, True), repeat=3):
        for scope in (old_mark_scope, new_mark_scope):
            scope.update(_LANES={provider: (lane, None)}, _executor=lambda enabled=enabled: lane if enabled else "api",
                         provider_for=lambda value: provider, _raise_no_metered_fallback_refusal=lambda *args: None)
        marks = [model] if marked else []
        expiry_error = OSError("evidence unavailable") if read_failure else None
        with (patch.object(lane_servability, "expire_lane_unserved_marks", side_effect=expiry_error),
              patch.object(adapters._reference_data_accessors, "resolve_lane_unserved_ids", return_value=marks)):
            before = _capture_mark_probe(old_mark, f"{provider}:{model}")
            after = _capture_mark_probe(new_mark, f"{provider}:{model}")
        assert before == after, (enabled, marked, read_failure, before, after)
    print("[OK] frozen main differential: executor × model cooldown × prompt size")
    print("[OK] frozen main differential: executor × mark × evidence read failure")


if __name__ == "__main__":
    verify_exact_route_selection_differential()
    verify_ready_gate_differential()
    verify_shared_readiness_gate_evidence()
    verify_joint_lane_selection_differential()


def verify_report_affirmation_implies_default_admission():
    from spendguard import models, reliability
    from spendguard.analyze.measurement import exact_route_gate_report, lane_servability, model_route_report
    from spendguard.generate.execution import adapters
    from spendguard.manage.admission import plan_admission
    from spendguard.store.reference_data import model_catalog

    lane, provider, model = "implication-lane", "implication-provider", "implication-model"
    select, scope = _selection_probe_from_adapter_source(Path(adapters.__file__), vars(adapters))
    cells = affirmed = 0
    for enabled, marked, model_cooling, lane_cooling, red, risk, auth in itertools.product(
            (False, True), (False, True), (False, True), (False, True), (False, True), (False, True),
            ("ok", "unknown", "missing")):
        rows = [{"kind": "lane", "resource": lane}] if red else []
        status = {"lanes": [{"lane": lane, "enabled": enabled, "auth": auth}]}
        risk_row = {"at_risk": risk, "known": True}
        observation = {"served": [model], "detail": {model: {"recent_ok": 1}}}
        mark = {"lane": lane, "provider": provider, "status": "measured", "verdict": "rejected"} if marked else None
        scope.update(_LANES={provider: (lane, None)}, _executor=lambda value=enabled: lane if value else "api",
                     _lane_for=adapters._lane_for, _lane_too_big=lambda *args: False,
                     _lane_model_cooling=lambda *args, value=model_cooling: value,
                     provider_for=lambda value: provider, PROVIDERS={provider: {}})
        with (patch.object(adapters, "_LANES", {provider: (lane, "lane_health")}),
              patch.object(adapters, "_executor", return_value=lane if enabled else "api"),
              patch.object(adapters, "_lane_cooling", return_value=lane_cooling),
              patch.object(adapters, "_lane_model_cooling", return_value=model_cooling),
              patch("importlib.import_module"),
              patch.object(reliability, "health_reds", return_value=rows),
              patch.object(plan_admission._execution_accessors, "resolve__lane_cooling", return_value=lane_cooling),
              patch.object(plan_admission._platform_accessors, "resolve_lanes_status", return_value=status),
              patch.object(plan_admission.reference_data_accessors, "resolve_lane_provider", return_value=provider),
              patch.object(plan_admission, "lane_risk", return_value=risk_row),
              patch.object(exact_route_gate_report, "_recorded_route_auth", return_value={"ok": True, "unknown": None, "missing": False}[auth]),
              patch.object(exact_route_gate_report, "_offline_route_headroom", return_value=not risk),
              patch.object(model_route_report, "_exact_route_active_mark", return_value=mark),
              patch.object(lane_servability, "observed_lane_models", return_value=observation),
              patch.object(models, "canonical_model_id", side_effect=lambda value: value),
              patch.object(model_catalog, "model_record", return_value={})):
            report = model_route_report._route_lane_evidence(lane, provider, model)
            if report["verdict"] == "served" and report["selection_exclusion"] is None:
                affirmed += 1
                assert plan_admission._ready(lane), (enabled, marked, model_cooling, lane_cooling, red, risk, auth, report)
                selected = select(f"{provider}:{model}", "prompt", max_tokens=1)
                assert selected[0] and selected[0][0] == lane, (enabled, marked, model_cooling, lane_cooling, red, risk, auth)
        cells += 1
    assert affirmed
    print(f"[OK] report affirmation implies default admission: {cells} cells, {affirmed} affirmed")


if __name__ == "__main__":
    verify_report_affirmation_implies_default_admission()


def verify_missing_binary_with_cached_success_implication():
    import json
    from types import SimpleNamespace
    from spendguard import lane_registry
    from spendguard.analyze.measurement import exact_route_gate_report, lane_servability, model_route_report, reliability
    from spendguard.generate.execution import adapters
    from spendguard.manage.admission import plan_admission
    from spendguard.platform import lanes

    lane, provider, model = "implication-lane", "implication-provider", "implication-model"
    spec = {"provider": provider, "creds": (), "login": "login"}
    with (patch.object(lane_registry, "lane_spec", return_value=spec),
          patch.object(lane_registry, "all_lanes", return_value=[lane]),
          patch.object(lanes, "_import_executor_module", return_value=SimpleNamespace(_bin=lambda: None)),
          patch.object(lanes, "_probe_cache_path") as path,
          patch("spendguard.generate.execution.execution_accessors.resolve__executor", return_value=lane),
          patch.object(adapters, "_LANES", {provider: (lane, "lane_health")}),
          patch.object(adapters, "_executor", return_value=lane),
          patch("importlib.import_module"),
          patch.object(adapters, "_lane_cooling", return_value=False),
          patch.object(adapters, "_lane_model_cooling", return_value=False),
          patch.object(reliability, "health_reds", return_value=[]),
          patch.object(plan_admission._execution_accessors, "resolve__lane_cooling", return_value=False),
          patch.object(plan_admission._platform_accessors, "resolve_lanes_status", side_effect=lanes.lanes_status),
          patch.object(plan_admission.reference_data_accessors, "resolve_lane_provider", return_value=provider),
          patch.object(exact_route_gate_report, "_offline_route_headroom", return_value=True),
          patch.object(model_route_report, "_exact_route_active_mark", return_value=None),
          patch.object(lane_servability, "observed_lane_models", return_value={"served": [model], "detail": {model: {"recent_ok": 1}}})):
        path.return_value.read_text.return_value = json.dumps({lane: {"ok": True}})
        admission_auth = lanes.lanes_status()["lanes"][0]["auth"]
        report_auth = exact_route_gate_report._recorded_route_auth(lane)
        assert admission_auth == "missing" and report_auth == "binary-missing", (admission_auth, report_auth)
        report = model_route_report._route_lane_evidence(lane, provider, model)
        admitted = plan_admission._ready(lane)
        assert report["verdict"] == "rejected" and report["selection_exclusion"] == "binary-missing" and not admitted
        assert report["gates"]["state"]["auth"]["reason"] == "binary-missing"
        assert not (report["verdict"] == "served" and not admitted)
    print("[OK] missing binary rejects cached success in report and admission")


if __name__ == "__main__":
    verify_missing_binary_with_cached_success_implication()
