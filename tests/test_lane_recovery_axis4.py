"""Axis-4: inventory every paid-routing edge across package and scripts, fail closed on new shapes.

The review denominator is routing edges, not all calls (embeddings, explicit paid probes and
capability-only API work are distinct). Dynamic **kwargs are exercised by chaos, not claimed
statically proven. Changed forwarding expressions or new edges require review here.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-recovery-axis4-")
import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
KEYS = {"metered_only", "_skip_lane", "shed"}
# Exact reviewed edges: file, enclosing function, callee, paid-routing expressions.
REVIEWED = {
    ("usage_bank.py", "execute_usage_bank_metered", "adapters.call", "metered_only=True"): "explicit estimated paid provider reliability replay",
    ("reliability.py", "_probe_metered_one", "_execution_accessors.resolve_call", "metered_only=True"): "explicit paid health probe",
    ("reliability.py", "_call_acceptance_route", "options.update", "metered_only=True"): "release row reserves catalog maximum, pins model and disables adapter and SDK retries",
    ("reliability.py", "_try_metered_call", "_execution_accessors.resolve_call", "metered_only=True"): "second release call is included in row bound and disables all resend paths",
    ("storm_submit.py", "_run_governed_realtime", "_execution_accessors.resolve_call", "metered_only=True"): "explicit paid storm",
    ("vendor_call.py", "call", "dispatch.admit", "shed=False"): "no saturation-to-paid bypass",
    ("vendor_call.py", "call", "_attempt", "metered_only=_shed_metered"): "admission cannot shed",
    ("vendor_call.py", "_run", "execution_accessors.resolve_call", "metered_only=metered_only"): "caller-paid flag forwarded",
    ("vendor_call.py", "discover_efforts", "execution_accessors.resolve_call", "metered_only=True"): "explicit paid measurement",
    ("lane_balance.py", "_run_task_on_api", "_execution_accessors.resolve_call", "metered_only=metered_only"): "pinned opt-in paid fan",
    ("adapters.py", "call", "dispatch.admit", "shed=False"): "no saturation-to-paid bypass",
    # A proved fallback enters the paid vendor bucket while its caller's lane permit remains reserved.
    ("adapters.py", "metered_attempt", "dispatch.admit", "shed=False"): "proved metered recovery gets vendor token pacing",
    ("adapters.py", "call", "call", "metered_only=metered_only"): "retry preserves explicit caller choice",
    ("adapters.py", "_call_once", "_call_once", "_skip_lane=True"): "recovery-proof guarded transition",
    ("adapters.py", "call", "_call_guarded", "metered_only=metered_only"): "explicit paid choice forwarded",
    ("adapters.py", "call", "_call_once", "_skip_lane=metered_only"): "explicit paid choice forwarded",
    ("thinking_budget_matrix.py", "_safe_call", "adapters.call", "metered_only=True"): "paid measurement",
    ("metered_intent_repro.py", "main", "lane_balance.bulk_delegate", "metered_only=True"): "paid opt-in repro",
    ("consumer_provider_smoke.py", "_run_strict", "adapters.call", "metered_only=True"): "paid capability probe",
    ("consumer_provider_smoke.py", "_run_text", "adapters.call", "metered_only=metered_only"): "smoke caller choice",
    ("consumer_provider_smoke.py", "measure", "adapters.call", "metered_only=True"): "paid measurement",
    ("consumer_provider_smoke.py", "run_live", "_run_text", "metered_only=True"): "explicit paid live opt-in",
    ("consumer_provider_smoke.py", "run_live", "_run_text", "metered_only=False"): "lane fidelity probe",
    ("live_validate_no_429_storm.py", "_run_governed_door", "lane_balance.bulk_delegate", "metered_only=True"): "paid storm test",
    ("measure_value_judge_run.py", "_caged_call", "adapters.call", "metered_only=True"): "explicit paid judge",
    ("panel_review.py", "run_panel", "lane_balance.bulk_delegate", "metered_only=True"): "explicit pinned metered conformance",
}

# Multiple calls can have the same static edge key. Each extra occurrence needs
# its own review; a set membership check alone would silently admit duplicates.
REVIEWED_EXTRA_OCCURRENCES = {
    ("adapters.py", "call", "call", "metered_only=metered_only"): (
        "model-not-found successor retry preserves the caller's paid choice",
    ),
}


def inventory_lane_paid_edges(sources):
    found, insufficient = [], []
    for path, source in sources:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            insufficient.append((str(path), "unparseable"))
            continue
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            flags = [k for k in node.keywords if k.arg in KEYS]
            if not flags:
                continue
            scope = node
            while scope in parents and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope = parents[scope]
            key = (path.name, getattr(scope, "name", "module"), ast.unparse(node.func),
                   ";".join(k.arg + "=" + ast.unparse(k.value) for k in flags))
            found.append((key, str(path), node.lineno))
    return found, insufficient


sources = [(p, p.read_text()) for directory in (ROOT / "src", ROOT / "scripts")
           for p in sorted(directory.rglob("*.py"))]
edges, insufficient = inventory_lane_paid_edges(sources)
unreviewed = [e for e in edges if e[0] not in REVIEWED]
reviewed = len(edges) - len(unreviewed)
print(f"Axis-4 paid-routing coverage: {reviewed}/{len(edges)} edges across {len(sources)} files; "
      f"UNREVIEWED={len(unreviewed)} INSUFFICIENT={len(insufficient)}")
assert not insufficient, insufficient
assert not unreviewed, unreviewed
edge_counts = {key: sum(edge[0] == key for edge in edges) for key in REVIEWED}
expected_counts = {key: 1 + len(REVIEWED_EXTRA_OCCURRENCES.get(key, ())) for key in REVIEWED}
assert not (set(REVIEWED_EXTRA_OCCURRENCES) - set(REVIEWED)), "extra occurrence lacks a reviewed edge"
assert edge_counts == expected_counts, "reviewed edge removed/duplicated; re-review the call graph"

# Inspect the actual ladder and the two dispatch entrances, not a one-file keyword claim.
adapter_tree = ast.parse((ROOT / "src/spendguard/generate/execution/adapters.py").read_text())
once = next(n for n in ast.walk(adapter_tree) if isinstance(n, ast.FunctionDef) and n.name == "_call_once")
names = [(ast.unparse(n.func), n.lineno) for n in ast.walk(once) if isinstance(n, ast.Call)]
line = dict(names)
assert line["lane_recovery.retry_free_lane"] < line["_shed_free_recovery"]
assert line["lane_queue.hold_free_recovery"] < line["_recovery.authorize_metered_recovery"] < line["_call_once"]
assert "_recovery.assert_metered_recovery" in ast.unparse(once)
assert "_recovery_proof.assert_metered_recovery" in ast.unparse(once)

# Anti-vacuity: a new bypass anywhere in the scan is unreviewed, never silently clean.
injected, _ = inventory_lane_paid_edges([(pathlib.Path("new_hook.py"),
                                         "def hook():\n    _execution_accessors.resolve_call('m', 'p', metered_only=True)\n")])
assert injected and injected[0][0] not in REVIEWED
print("planted resolver-form paid-routing violation: REJECTED")

# Also inventory direct SDK sends: these are explicit transport/capability experiments rather than
# lane-eligible fallovers. The shared adapters' aliased create/stream sends are covered as sinks too.
SDK_REVIEWED = {
    ("submit.py", "_preflight_first_request", "client.chat.completions.create"): 1,
    ("submit.py", "_preflight_first_request", "client.messages.create"): 1,
    ("experiment.py", "_call", "anthropic.Anthropic(api_key=key).messages.create"): 1,
    ("experiment.py", "_call", "oc.chat.completions.create"): 2,
    ("refresh.py", "_llm_lookup", "client.messages.create"): 1,  # web-search tool, absent on prompt lanes
    ("cachetest.py", "_run_calls", "c.messages.create"): 1,
    ("cachetest.py", "_run_calls", "c.chat.completions.create"): 1,
    ("streaming_transport_probe.py", "one", "c.chat.completions.create"): 2,
    ("concurrency_probe.py", "_raw_one", "_client.chat.completions.create"): 1,
    ("adapters.py", "_astream", "c.messages.stream"): 1,
    # Both direct paths go through admission; their callers record attempts and apply
    # the remaining deadline, including failure settlement in the context manager.
    ("adapters.py", "_anth_msg_attempt", "c.messages.stream"): 1,
    ("adapters.py", "_bounded_create_attempt", "_raw_create"): 1,
    ("adapters.py", "_worker", "_raw_create"): 1,
    # The cutoff probe intentionally discards this first bounded reply. Its SDK
    # transport is scoped to one attempt, and the second paid call is reserved.
    ("reliability.py", "_cut_off_metered_reply", "client.chat.completions.create"): 1,
}
def inventory_direct_sdk_sinks(sources):
    sdk_found = {}
    for path, source in sources:
        tree = ast.parse(source)
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            callee = ast.unparse(node.func)
            if callee == "_execution_accessors.admit_prepared_provider_call" and node.args:
                callee = ast.unparse(node.args[0])
            scope = node
            while scope in parents and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope = parents[scope]
            if isinstance(node.func, ast.Name) and isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assignments = [assignment for assignment in ast.walk(scope)
                               if isinstance(assignment, ast.Assign) and assignment.lineno < node.lineno
                               and any(isinstance(target, ast.Name) and target.id == node.func.id
                                       for target in assignment.targets)]
                if assignments and callee != "_raw_create":
                    callee = ast.unparse(max(assignments, key=lambda assignment: assignment.lineno).value)
            if callee != "_raw_create" and not any(s in callee for s in (
                    ".chat.completions.create", ".messages.create", ".responses.create", ".messages.stream")):
                continue
            key = (path.name, getattr(scope, "name", "module"), callee)
            sdk_found[key] = sdk_found.get(key, 0) + 1
    return sdk_found

def test_written_and_aliased_sdk_sinks():
    synthetic = [(pathlib.Path("synthetic.py"), "def probe(client):\n    _raw_create = factory()\n    _raw_create()\n    create = client.messages.create\n    create()\n")]
    found = inventory_direct_sdk_sinks(synthetic)
    assert ("synthetic.py", "probe", "_raw_create") in found, found
    assert ("synthetic.py", "probe", "client.messages.create") in found, found
    wrapped = [(pathlib.Path("wrapped.py"), "def probe(client):\n    _execution_accessors.admit_prepared_provider_call(client.messages.stream)\n    _execution_accessors.admit_prepared_provider_call(_raw_create)\n")]
    wrapped_found = inventory_direct_sdk_sinks(wrapped)
    assert ("wrapped.py", "probe", "client.messages.stream") in wrapped_found, wrapped_found
    assert ("wrapped.py", "probe", "_raw_create") in wrapped_found, wrapped_found


if __name__ == "__main__":
    test_written_and_aliased_sdk_sinks()
sdk_found = inventory_direct_sdk_sinks(sources)
assert sdk_found == SDK_REVIEWED, {"UNREVIEWED": set(sdk_found) - set(SDK_REVIEWED), "actual": sdk_found}
print(f"Axis-4 SDK sink coverage: {sum(sdk_found.values())}/{sum(SDK_REVIEWED.values())}; UNREVIEWED=0 INSUFFICIENT=0")
print("GREEN Axis-4: reviewed paid transitions; unknown edges fail closed")
