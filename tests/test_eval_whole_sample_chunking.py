"""Offline checks for complete sample evaluation and chunk combination."""
import json
import os

assert os.environ.get("SPENDGUARD_HOME"), "set an isolated SPENDGUARD_HOME before interpreter startup"
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
from spendguard.manage.admission import bulkgate  # noqa: E402

WHOLE_ITEM_LIMIT = 2
call_prompts = []
reply_mode = ["pass"]
TAIL_FAILURE = "failure-at-the-tail"
OLD_PREFIX_LENGTH = 12000
bulkgate._eval_prompt_fits = lambda judge, prompt, schema: (
    (prompt.count("test-item-") <= WHOLE_ITEM_LIMIT) if schema != bulkgate._EVAL_COMBINE_SCHEMA else True)


def fake_whole_sample_judge(model, prompt, **kwargs):
    call_prompts.append(prompt)
    if reply_mode[0] == "call error":
        raise RuntimeError("offline provider rejection")
    if reply_mode[0] == "returned error":
        return {"error": "offline provider rejection"}
    if reply_mode[0] == "whole malformed":
        return {"text": "invalid"}
    if kwargs["schema"] == bulkgate._EVAL_CHUNK_SCHEMA:
        if reply_mode[0] == "unparseable":
            return {"text": "invalid"}
        items = json.loads(prompt.split("\nITEMS:\n", 1)[1])
        reply = {"items": [{"key": item["key"], "result": "pass", "finding": "ok"} for item in items],
                 "chunk_verdict": "pass"}
    elif kwargs["schema"] == bulkgate._EVAL_COMBINE_SCHEMA:
        if reply_mode[0] == "combine malformed":
            return {"text": "invalid"}
        reply = {"decidable": reply_mode[0] != "undecidable", "pass": True, "score": 1, "rationale": "ok"}
    else:
        passed = TAIL_FAILURE not in prompt
        reply = {"pass": passed, "score": int(passed), "rationale": "checked whole sample"}
    return {"text": json.dumps(reply)}


bulkgate._execution_accessors.resolve_call = fake_whole_sample_judge
sample = [f"test-item-{index}" + "x" * OLD_PREFIX_LENGTH for index in range(WHOLE_ITEM_LIMIT + 1)]
verdict = bulkgate.eval_job("whole-sample-test", "all pass", sample, model="judge")
assert verdict["pass"] and verdict["method"] == "chunked" and verdict["calls"] == 3
assert all(sum(item in prompt for prompt in call_prompts) == 1 for item in sample)
bulkgate.eval_job("whole-sample-test", "all pass", sample, model="judge")
assert bulkgate._gate_db().execute(
    "SELECT COUNT(*) FROM gate_ledger WHERE sig = ?", ("whole-sample-test",)
).fetchone()[0] == 1
status = bulkgate.gate_status("whole-sample-test")
assert status["eval_method"] == "chunked" and status["eval_calls"] == verdict["calls"]
call_prompts.clear()
call_prompts.clear()
verdict = bulkgate.eval_job("whole-single-test", "all pass", sample[:WHOLE_ITEM_LIMIT], model="judge")
assert verdict["pass"] and verdict["method"] == "whole" and verdict["calls"] == 1
assert all(item in call_prompts[0] for item in sample[:WHOLE_ITEM_LIMIT])
assert bulkgate.EVAL_JUDGES_WHOLE_SAMPLE is True
long_sample = ["x" * OLD_PREFIX_LENGTH, TAIL_FAILURE]
call_prompts.clear()
verdict = bulkgate.eval_job("whole-tail-test", "all pass", long_sample, model="judge")
assert bulkgate.EVAL_JUDGES_WHOLE_SAMPLE is True and not verdict["pass"] and TAIL_FAILURE in call_prompts[0]
reply_mode[0] = "unparseable"
verdict = bulkgate.eval_job("whole-parse-test", "all pass", sample, model="judge")
assert not verdict["pass"] and verdict["failure"] == "unparseable chunk reply"
reply_mode[0] = "undecidable"
verdict = bulkgate.eval_job("whole-undecidable-test", "all pass", sample, model="judge")
assert not verdict["pass"] and verdict["failure"] == "bar not decidable from per-item results; sample exceeds one judge call"
bulkgate._eval_prompt_fits = lambda judge, prompt, schema: False
call_prompts.clear()
verdict = bulkgate.eval_job("whole-oversized-string", "all pass", "oversized", model="judge")
assert verdict["failure"] == "pre-joined sample exceeds one judge call" and not call_prompts
verdict = bulkgate.eval_job("whole-oversized-item", "all pass", ["oversized"], model="judge")
assert verdict["failure"] == "single item exceeds one judge call" and not call_prompts
reply_mode[0] = "whole malformed"
bulkgate._eval_prompt_fits = lambda judge, prompt, schema: True
verdict = bulkgate.eval_job("whole-malformed", "all pass", sample, model="judge")
assert not verdict["pass"] and verdict["failure"] == "unparseable whole reply"
assert bulkgate.gate_status("whole-malformed")["eval_failure"] == verdict["failure"]
reply_mode[0] = "call error"
verdict = bulkgate.eval_job("whole-call-error", "all pass", sample, model="judge")
assert not verdict["pass"] and verdict["failure"].startswith("judge call error:")
assert bulkgate.gate_status("whole-call-error")["eval_failure"] == verdict["failure"]
bulkgate._eval_prompt_fits = lambda judge, prompt, schema: (
    (prompt.count("test-item-") <= WHOLE_ITEM_LIMIT) if schema != bulkgate._EVAL_COMBINE_SCHEMA else True)
reply_mode[0] = "returned error"
verdict = bulkgate.eval_job("returned-call-error", "all pass", sample, model="judge")
assert not verdict["pass"] and verdict["failure"].startswith("judge call error:")
assert bulkgate.gate_status("returned-call-error")["eval_failure"] == verdict["failure"]
reply_mode[0] = "combine malformed"
verdict = bulkgate.eval_job("combine-malformed", "all pass", sample, model="judge")
assert not verdict["pass"] and verdict["failure"] == "unparseable combining reply"
assert bulkgate.gate_status("combine-malformed")["eval_failure"] == verdict["failure"]
reply_mode[0] = "pass"
bulkgate._eval_prompt_fits = lambda judge, prompt, schema: (
    prompt.count("test-item-") <= WHOLE_ITEM_LIMIT if schema != bulkgate._EVAL_COMBINE_SCHEMA else False)
verdict = bulkgate.eval_job("combine-oversized", "all pass", sample, model="judge")
assert not verdict["pass"] and verdict["failure"] == "item results exceed one combining call"
assert bulkgate.gate_status("combine-oversized")["eval_failure"] == verdict["failure"]
for signature in ("whole-parse-test", "whole-undecidable-test", "whole-oversized-string", "whole-oversized-item"):
    status = bulkgate.gate_status(signature)
    assert status["eval_failure"] and not status["eval_verdict"]
print("OK test_eval_whole_sample_chunking")
