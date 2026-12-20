"""Gate judge admission must precede every preview call."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-gate-judge-preflight-")
import contextlib
import io
import json
import os
import tempfile
from unittest.mock import patch

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-judge-preflight-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")

from spendguard.generate.execution import adapters  # noqa: E402
from spendguard.manage.admission import plan_admission  # noqa: E402
from spendguard.manage.admission import bulkgate  # noqa: E402
from spendguard.manage.routing import lane_balance, routing_accessors  # noqa: E402
from spendguard.platform import lanes  # noqa: E402
from spendguard.store import configuration  # noqa: E402

class PreviewJob:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def note_estimate(self, *args):
        pass

    def test(self, count, run, verify_fn):
        return run(count)

    def eval(self, *args, **kwargs):
        return {"pass": True}


judge = "openai:example-judge"
preview_calls = []
with (patch.object(adapters, "_lane_for", return_value=None),
      patch.object(adapters, "provider_for", return_value="openai"),
      patch.object(plan_admission, "_ready", return_value=False),
      patch.object(routing_accessors, "resolve_bulk_delegate", side_effect=lambda *a, **k: preview_calls.append(a)),
      patch.object(routing_accessors, "resolve_lane_fan_estimate", return_value={"viable": True}),
      patch.object(lane_balance._lane_gate_accessors, "resolve_gated_batch", return_value=PreviewJob()),
      contextlib.redirect_stdout(io.StringIO()) as out,
      contextlib.redirect_stderr(io.StringIO()) as err):
    code = lanes._run_lane_bulk_gate_cli(["task"], "intent", None, None, None, True, "bar", None, judge)
record = json.loads(out.getvalue())
assert code != 0
assert not preview_calls
assert record["blocked_party"] == "eval_judge"
assert record["judge_model"] == judge
assert record["remedy_config_key"] == "gate.eval_model"
assert record["remedy_cli_option"] == "--eval-model"
assert judge in err.getvalue()
assert "No ready subscription lane serves the eval judge" in err.getvalue()
print("[OK] inadmissible judge refused before preview with structured remedy")

with (patch.object(adapters, "_lane_for", return_value=("fixture-lane",)),
      patch.object(adapters, "provider_for", return_value="fixture-provider"),
      patch.object(plan_admission, "_ready", return_value=True),
      patch.object(adapters, "expire_judge_lane_marks"),
      patch.object(adapters, "_lane_model_cooling", return_value=True)):
    try:
        lane_balance._preflight_lane_gate_judge(judge)
    except Exception as error:
        assert judge in str(error)
        assert "cooling" in str(error)
    else:
        raise AssertionError("cooling judge was admitted")
print("[OK] cooling judge refusal identifies the actual reason")

# Exercise the registered option through CLI parsing, then the same API-only refusal.
with (patch.object(adapters, "_lane_for", return_value=None),
      patch.object(adapters, "provider_for", return_value="openai"),
      patch.object(routing_accessors, "resolve_bulk_delegate", side_effect=lambda *a, **k: preview_calls.append(a)),
      patch.object(routing_accessors, "resolve_lane_fan_estimate", return_value={"viable": True}),
      patch.object(lane_balance._lane_gate_accessors, "resolve_gated_batch", return_value=PreviewJob()),
      patch("sys.stdin", io.StringIO("task\n")),
      contextlib.redirect_stdout(io.StringIO()) as out,
      contextlib.redirect_stderr(io.StringIO())):
    code = lanes._run_lane_bulk_cli_inner([
        "--bulk", "intent", "--gate", "--refuse-billed", "--quality-bar", "bar", "--eval-model", judge])
record = json.loads(out.getvalue())
assert code != 0 and record["judge_model"] == judge
assert not preview_calls
print("[OK] registered judge option refuses API-only model before preview")

with (patch.object(configuration, "reclaim_config_value", return_value="config-judge"),
      patch.object(configuration, "advisor_judge_model", return_value="default-judge"),
      patch.dict(os.environ, {"SPENDGUARD_EVAL_MODEL": "environment-judge"})):
    assert bulkgate.gate_eval_model("option-judge") == "option-judge"
    assert bulkgate.gate_eval_model() == "environment-judge"
    del os.environ["SPENDGUARD_EVAL_MODEL"]
    assert bulkgate.gate_eval_model() == "config-judge"
    with patch.object(configuration, "reclaim_config_value", return_value=None):
        assert bulkgate.gate_eval_model() == "default-judge"
print("[OK] judge precedence: option > environment > config > default")

with (patch.object(adapters, "_lane_for", return_value=None),
      patch.object(adapters, "provider_for", return_value="fixture-provider"),
      patch.object(lane_balance, "recorded_lane_gate_judge_state",
                   return_value=(None, None, "", [("fixture-ready-lane", ["fixture-ready-model"])]), create=True)):
    try:
        lane_balance._preflight_lane_gate_judge(judge)
    except Exception as error:
        assert "fixture-ready-lane" in str(error) and "fixture-ready-model" in str(error)
    else:
        raise AssertionError("judge without a lane must be refused")
