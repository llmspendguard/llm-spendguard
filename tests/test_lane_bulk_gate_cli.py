"""Offline CLI integration: gate, cross-work refusal, and checkpoint resume."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-bulk-gate-cli-")
import contextlib
import io
import json
import os
import tempfile
import types
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="sg-lane-gate-cli-"))
os.environ["SPENDGUARD_ENFORCE"] = "block"
os.environ["SPENDGUARD_LANE_ATTEMPTS"] = "1"
os.environ["SPENDGUARD_LANE_LANE_JSON_REASK"] = "0"
os.environ["SPENDGUARD_LANE_QUEUE_DEADLINE_S"] = "0"

from spendguard import adapters, dispatch, lane_bandit, lane_catalog, lane_economics  # noqa: E402
from spendguard.manage.admission import bulkgate  # noqa: E402
from spendguard.manage.routing import lane_balance  # noqa: E402
from spendguard.platform import lanes as cli_lanes  # noqa: E402
from spendguard.store.reference_data import reference_data_accessors  # noqa: E402

reference_data_accessors.resolve_lane_listing_model_ids = lambda lane: ["g-high"] if lane == "gemini" else None
lane_balance._preflight_lane_gate_judge = lambda model: None
lane_catalog.arms = lambda flt=None: [("gemini", "g-high")]
lane_catalog.lane_provider = lambda lane: "gemini"
lane_bandit._arm_cooling = lambda lane, model: False
lane_bandit.arm_stats = lambda intent: {("gemini", "g-high"): {"winrate": 1.0, "trials": 2}}
lane_economics.prompt_lane_reserved = lambda lane: False
adapters._lane_cooling = lambda lane: False
dispatch.acquire = lambda *args, **kwargs: 0.0
dispatch.release = lambda *args, **kwargs: None
calls = []
SCHEMA_TEST_OUTPUT_TOKENS = 512
schema_lane_reply = "ok"
schema_lane_calls = []

def fake_schema_lane_transport(prompt, **kwargs):
    schema_lane_calls.append(prompt)
    return {"text": schema_lane_reply, "error": None, "in_tok": 0, "out_tok": 0}

schema_lane = types.SimpleNamespace(run_prompt=fake_schema_lane_transport)
adapters._lane_for = lambda provider, *args: (lane_catalog.arms()[0][0], schema_lane)
adapters._authoritative_lane_auth_status = lambda lane: None

def fake_lane_call(model, prompt, **kwargs):
    calls.append(prompt)
    if expected_schema:
        assert kwargs.get("schema") == expected_schema
        return adapters._call_once(model, prompt, schema=expected_schema, no_metered_fallback=True,
                                   max_tokens=SCHEMA_TEST_OUTPUT_TOKENS, _no_sub=True)
    return {"text": "ok", "cost": 0}
adapters.call = fake_lane_call
expected_schema = None
judge_identity = "test-judge"

def fake_lane_eval(signature, bar, sample, model=None, no_metered_fallback=False, shared_context=None,
                   intent=None, n_sampled=None, n_judged=None, n_excluded=None):
    assert no_metered_fallback and sample and bar
    assert model == judge_identity
    assert intent and n_judged == len(sample) and n_sampled == n_judged + n_excluded
    bulkgate.record_eval(signature, bar, True, model=model, method="whole")
    return {"pass": True}
bulkgate.eval_job = fake_lane_eval

base = Path(os.environ["SPENDGUARD_HOME"])
task_file = base / "tasks.jsonl"
task_file.write_text("".join(json.dumps(f"task-{i}") + "\n" for i in range(bulkgate.preview_max() + 2)))
checkpoint = base / "checkpoint.jsonl"
common = ["--bulk", "test-intent", "--jsonl", "--file", str(task_file), "--refuse-billed",
          "--eval-model", judge_identity]

def invoke_lane_cli(arguments):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli_lanes.main(arguments)
    return code, stdout.getvalue(), stderr.getvalue()

with patch.object(lane_balance, "bulk_delegate", return_value=[]) as captured_fan:
    invoke_lane_cli(common)
    assert captured_fan.call_args.kwargs.get("eval_model") == judge_identity

code, output, error = invoke_lane_cli(common + ["--gate", "--quality-bar", "The outputs answer the task"])
assert code == 0, (code, output, error)
gate = json.loads(output)
signature = gate["signature"]
assert gate["gate_status"]["fresh"] and calls
assert gate["gate_status"]["eval_model"] == judge_identity
assert len(gate["sampled_task_indexes"]) == bulkgate.preview_max()
assert {json.loads(task_file.read_text().splitlines()[index]) for index in gate["sampled_task_indexes"]} == set(calls)
code, output, error = invoke_lane_cli(common + ["--checkpoint", str(checkpoint), "--gate-sig", signature])
assert code in (None, 0), (code, output, error)
output_file = base / "results.jsonl"
code, output, error = invoke_lane_cli(common + ["--checkpoint", str(checkpoint), "--gate-sig", signature, "--out", str(output_file)])
assert code in (None, 0) and len(output_file.read_text().splitlines()) == len(task_file.read_text().splitlines())
first_count = len(calls)
code, output, error = invoke_lane_cli(common + ["--checkpoint", str(checkpoint), "--gate-sig", signature])
assert code in (None, 0) and len(calls) == first_count, (code, output, error)
other = common.copy()
other[1] = "other-intent"
code, output, error = invoke_lane_cli(other + ["--checkpoint", str(base / "other.jsonl"), "--gate-sig", signature])
assert code not in (None, 0), (code, output, error)
refusal = json.loads(output)
assert refusal.get("reason_class") == "gate_not_satisfied", refusal
assert "--gate" in error and "--gate-sig" in error, error
expected_schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
schema_file = base / "schema.json"
schema_file.write_text(json.dumps(expected_schema))
schema_args = common + ["--schema-file", str(schema_file)]
code, output, error = invoke_lane_cli(schema_args + ["--gate", "--quality-bar", "The outputs answer the task"])
assert code not in (None, 0), (code, output, error)
assert schema_lane_calls, (code, output, error)
schema_lane_reply = json.dumps({"answer": "ok"})
code, output, error = invoke_lane_cli(schema_args + ["--gate", "--quality-bar", "The outputs answer the task"])
assert code == 0, (code, output, error)
schema_signature = json.loads(output)["signature"]
assert schema_signature != signature
before_schema_resume = len(calls)
code, output, error = invoke_lane_cli(schema_args + ["--checkpoint", str(checkpoint), "--gate-sig", schema_signature])
assert code in (None, 0), (code, output, error)
assert len(calls) - before_schema_resume == len(task_file.read_text().splitlines()), "changed schema reused stale checkpoint results"
code, output, error = invoke_lane_cli(common + ["--checkpoint", str(base / "mismatch.jsonl"), "--gate-sig", schema_signature])
assert json.loads(output)["reason_class"] == "gate_not_satisfied", (code, output, error)
print("[OK] lane bulk CLI gate, work binding, structured refusal, and resume")

# The scope only permits the configured preview; it cannot authorize a larger fan.
try:
    with lane_balance._lane_gate_preview_scope():
        lane_balance.require_lane_bulk_gate("scope-test", bulkgate.preview_max() + 1, None, None, None, True, None, None,
                                            eval_model=judge_identity)
except bulkgate.GateBlocked:
    pass
else:
    raise AssertionError("preview scope authorized an oversized fan")

# Content-based selection is reproducible, spans the job, and resists reordering.
large_tasks = [f"sample-task-{index}" for index in range(bulkgate.preview_max() * bulkgate.preview_max())]
selected = lane_balance._lane_gate_sample_indexes(large_tasks, signature, bulkgate.preview_max())
assert selected != list(range(bulkgate.preview_max()))
assert min(selected) < len(large_tasks) // 2 < max(selected)
assert selected == lane_balance._lane_gate_sample_indexes(large_tasks, signature, bulkgate.preview_max())
reordered = list(reversed(large_tasks))
assert {large_tasks[index] for index in selected} == {reordered[index] for index in lane_balance._lane_gate_sample_indexes(reordered, signature, bulkgate.preview_max())}
changed = large_tasks + ["new-task"]
assert {large_tasks[index] for index in selected} != {changed[index] for index in lane_balance._lane_gate_sample_indexes(changed, signature, bulkgate.preview_max())}
assert lane_balance._lane_gate_sample_indexes(large_tasks[:bulkgate.preview_max()], signature, bulkgate.preview_max()) == list(range(bulkgate.preview_max()))

# Checkpoint work identity tracks template and reasoning changes even with the gate bypassed.
expected_schema = None
identity_checkpoint = base / "identity-checkpoint.jsonl"
identity_task = ["identity-task"]
identity_options = {"checkpoint": str(identity_checkpoint), "force": True, "refuse_billed": True,
                    "template_id": "identity-template", "template_version": "initial"}
identity_count = len(calls)
lane_balance.bulk_delegate(identity_task, "identity-intent", **identity_options)
assert len(calls) == identity_count + len(identity_task)
lane_balance.bulk_delegate(identity_task, "identity-intent", **identity_options)
assert len(calls) == identity_count + len(identity_task)
identity_options["template_version"] = "changed"
lane_balance.bulk_delegate(identity_task, "identity-intent", **identity_options)
assert len(calls) == identity_count + 2 * len(identity_task), "changed template reused checkpoint"
identity_options["reasoning"] = "high"
lane_balance.bulk_delegate(identity_task, "identity-intent", **identity_options)
assert len(calls) == identity_count + 3 * len(identity_task), "changed reasoning reused checkpoint"
