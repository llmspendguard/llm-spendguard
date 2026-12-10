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


# Selectable offline reproductions run before the historical script checks.
import sys  # noqa: E402
from collections import UserDict  # noqa: E402


def run_whole_judging_regression(case):
    prompts = []
    bad = "broken-tail"
    original_fit = bulkgate._eval_prompt_fits

    def fit_regression_prompt(judge, prompt, schema):
        return prompt.count("sample-entry") <= WHOLE_ITEM_LIMIT

    def judge_regression_content(model, prompt, **kwargs):
        prompts.append(prompt)
        properties = kwargs["schema"].get("properties", {})
        if "items" in properties:
            items = json.loads(prompt.split("\nITEMS:\n", 1)[1])
            rows = [{"key": row["key"], "result": "fail" if bad in str(row["item"]) else "pass",
                     "finding": "failed" if bad in str(row["item"]) else "passed"} for row in items]
            result = {"items": rows, "chunk_verdict": "fail" if any(row["result"] == "fail" for row in rows) else "pass"}
        elif "decidable" in properties and "pass" not in properties:
            result = {"decidable": case != "cross-item"}
        elif "decidable" in properties:
            passed = '"fail"' not in prompt and bad not in prompt
            if case == "chunk-verdict":
                passed = '"chunk_verdict"' in prompt and '"fail"' not in prompt
            result = {"decidable": True, "pass": passed, "score": int(passed), "rationale": "checked results"}
        else:
            passed = bad not in prompt
            result = {"pass": passed, "score": int(passed), "rationale": "checked sample"}
        return {"text": json.dumps(result)}

    bulkgate._eval_prompt_fits = fit_regression_prompt
    bulkgate._execution_accessors.resolve_call = judge_regression_content
    sample = [f"sample-entry-{index}" for index in range(WHOLE_ITEM_LIMIT + 1)]
    if case == "cross-item":
        verdict = bulkgate.eval_job(case, "items must be consistent with one another", sample, model="judge")
        assert not verdict["pass"] and verdict["calls"] == 1
        assert all("\nITEMS:\n" not in prompt for prompt in prompts)
        preflight = prompts[0]
        assert all(item not in preflight for item in sample)
        assert all(requirement in preflight for requirement in
                   ("independently", "pass/fail", "short findings", "relationships", "ordering",
                    "duplicates", "consistency across items", "not decidable"))
    elif case == "iterable":
        sample[-1] += bad
        verdict = bulkgate.eval_job(case, "each item passes", iter(sample), model="judge")
        assert not verdict["pass"] and any(bad in prompt for prompt in prompts)
    elif case == "empty":
        verdict = bulkgate.eval_job(case, "each item passes", [], model="judge")
        assert not verdict["pass"] and verdict["failure"]
    elif case == "conversion":
        bulkgate.eval_job(case, "each item passes", ["ok"], model="judge")
        class BrokenSample:
            def __iter__(self):
                raise RuntimeError("conversion failed")
        verdict = bulkgate.eval_job(case, "each item passes", BrokenSample(), model="judge")
        assert not verdict["pass"] and "conversion failed" in verdict["failure"]
        assert not bulkgate.gate_status(case)["eval_verdict"]
    elif case == "resolver":
        bulkgate.eval_job(case, "each item passes", ["ok"], model="judge")
        def fail_regression_resolver(*args):
            raise RuntimeError("resolver failed")
        bulkgate._eval_prompt_fits = fail_regression_resolver
        verdict = bulkgate.eval_job(case, "each item passes", ["ok"], model="judge")
        assert not verdict["pass"] and "resolver failed" in verdict["failure"]
        assert not bulkgate.gate_status(case)["eval_verdict"]
    elif case == "json":
        verdict = bulkgate.eval_job(case, "each item passes", [UserDict({"z": [1, True], "a": "source"})], model="judge")
        assert verdict["pass"] and '{"a": "source", "z": [1, true]}' in prompts[0]
        assert "input" in prompts[0] and "output" in prompts[0]
    elif case == "json-chunk":
        sample = [UserDict({"z": [True], "a": f"sample-entry-{index}"})
                  for index in range(WHOLE_ITEM_LIMIT + 1)]
        verdict = bulkgate.eval_job(case, "each item passes", sample, model="judge")
        assert verdict["pass"] and all('"a"' in json.loads(prompt.split("\nITEMS:\n", 1)[1])[0]["item"]
                                       for prompt in prompts if "\nITEMS:\n" in prompt)
        assert all("input" in prompt and "output" in prompt for prompt in prompts if "\nITEMS:\n" in prompt)
    elif case == "zero-results":
        from spendguard.manage.admission.sample_judging import _eval_combine_results
        verdict, failure = _eval_combine_results("judge", "bar", [], [], fit_regression_prompt,
                                                  lambda *args: (_ for _ in ()).throw(AssertionError()), lambda x: x)
        assert verdict is None and failure
    elif case == "chunk-item":
        sample[-1] += bad
        verdict = bulkgate.eval_job(case, "each item passes", sample, model="judge")
        assert not verdict["pass"] and any(bad in prompt for prompt in prompts)
        combined = next(prompt for prompt in prompts if "\nITEM RESULTS:\n" in prompt)
        rows = json.loads(combined.split("\nITEM RESULTS:\n", 1)[1].split("\nCHUNK VERDICTS:\n", 1)[0])
        assert len(rows) == len(sample) and any(row["result"] == "fail" for row in rows)
    elif case == "chunk-verdict":
        verdict = bulkgate.eval_job(case, "each item passes", sample, model="judge")
        assert verdict["pass"] and '"chunk_verdict"' in prompts[-1]
    bulkgate._eval_prompt_fits = original_fit
    print("OK regression", case)


selected_regression = os.environ.get("SPENDGUARD_JUDGING_REGRESSION")
if selected_regression:
    run_whole_judging_regression(selected_regression)
    sys.exit(0)
for regression_case in ("cross-item", "iterable", "empty", "conversion", "resolver", "json",
                        "json-chunk", "chunk-item", "chunk-verdict", "zero-results"):
    run_whole_judging_regression(regression_case)

def fake_whole_sample_judge(model, prompt, **kwargs):
    call_prompts.append(prompt)
    if reply_mode[0] == "call error":
        raise RuntimeError("offline provider rejection")
    if reply_mode[0] == "returned error":
        return {"error": "offline provider rejection"}
    if reply_mode[0] == "whole malformed":
        return {"text": "invalid"}
    if set(kwargs["schema"].get("properties", {})) == {"decidable"}:
        reply = {"decidable": True}
    elif kwargs["schema"] == bulkgate._EVAL_CHUNK_SCHEMA:
        if reply_mode[0] == "unparseable":
            return {"text": "invalid"}
        items = json.loads(prompt.split("\nITEMS:\n", 1)[1])
        rows = [{"key": item["key"], "result": "fail" if TAIL_FAILURE in item["item"] else "pass",
                 "finding": "failed" if TAIL_FAILURE in item["item"] else "passed"} for item in items]
        reply = {"items": rows, "chunk_verdict": "fail" if any(row["result"] == "fail" for row in rows) else "pass"}
    elif kwargs["schema"] == bulkgate._EVAL_COMBINE_SCHEMA:
        if reply_mode[0] == "combine malformed":
            return {"text": "invalid"}
        rows = json.loads(prompt.split("\nITEM RESULTS:\n", 1)[1].split("\nCHUNK VERDICTS:\n", 1)[0])
        verdicts = json.loads(prompt.split("\nCHUNK VERDICTS:\n", 1)[1].split("\nDecide ", 1)[0])
        passed = bool(rows and verdicts) and all(row["result"] != "fail" for row in rows) and all(
            verdict["chunk_verdict"] != "fail" for verdict in verdicts)
        reply = {"decidable": reply_mode[0] != "undecidable", "pass": passed, "score": int(passed), "rationale": "checked"}
    else:
        passed = TAIL_FAILURE not in prompt
        reply = {"pass": passed, "score": int(passed), "rationale": "checked whole sample"}
    return {"text": json.dumps(reply)}


bulkgate._execution_accessors.resolve_call = fake_whole_sample_judge
sample = [f"test-item-{index}" + "x" * OLD_PREFIX_LENGTH for index in range(WHOLE_ITEM_LIMIT + 1)]
verdict = bulkgate.eval_job("whole-sample-test", "all pass", sample, model="judge")
assert verdict["pass"] and verdict["method"] == "chunked" and verdict["calls"] == 4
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
